"""Repository: persistence for notifications (canonical + per-user inbox)."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional, Sequence, Tuple

from sqlalchemy import and_, exists, false, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session, aliased

from app.models.holiday import Holiday
from app.models.notice import Notice, NoticeTarget
from app.models.notification import (
    Notification,
    TenantNotificationScheduleConfig,
    UserDeviceToken,
    UserNotification,
    UserNotificationSettings,
)
from app.models.role import Role, user_roles
from app.models.syllabus import Syllabus
from app.models.tenant import Tenant
from app.models.user import User, UserRole
from app.services.homework_access import (
    HomeworkViewerContext,
    resolve_student_user_ids_for_notice_targets,
    resolve_teacher_user_ids_for_class_scope,
)
from app.services.notice_access import is_notice_consumer

VALID_MODULES = ("syllabus", "holiday", "notice", "exam", "general")

_TENANT_WIDE_MODULES = ("general", "holiday", "exam")


def _notice_target_matches_scope(scope) -> object:
    """EXISTS clause: notice target row matches one class/division scope."""
    base = and_(
        NoticeTarget.notice_id == Notice.id,
        NoticeTarget.is_deleted == False,  # noqa: E712
    )
    if scope.class_division_id is not None:
        return exists(
            select(NoticeTarget.id).where(
                base,
                or_(
                    NoticeTarget.division_id == scope.class_division_id,
                    and_(
                        NoticeTarget.class_id == scope.class_id,
                        NoticeTarget.division_id.is_(None),
                    ),
                ),
            )
        )
    return exists(
        select(NoticeTarget.id).where(
            base,
            NoticeTarget.class_id == scope.class_id,
        )
    )


def _notice_has_no_class_targets() -> object:
    """True when the notice has no class/division target rows (tenant-wide for its audience)."""
    return ~exists(
        select(NoticeTarget.id).where(
            NoticeTarget.notice_id == Notice.id,
            NoticeTarget.is_deleted == False,  # noqa: E712
        )
    )


def _notice_entity_visible_clause(
    *,
    tenant_id: int,
    viewer_context: HomeworkViewerContext,
) -> object:
    """Inbox row visible when its linked notice is in the viewer's role/class scope."""
    now = datetime.utcnow()
    published_filters = []
    if viewer_context.published_only:
        published_filters = [
            Notice.status == "PUBLISHED",
            Notice.is_published == True,  # noqa: E712
            or_(Notice.expiry_date.is_(None), Notice.expiry_date >= now),
        ]

    base_notice = and_(
        Notice.id == UserNotification.entity_id,
        Notice.tenant_id == tenant_id,
        Notice.is_deleted == False,  # noqa: E712
        *published_filters,
    )

    if viewer_context.kind == "teacher":
        teacher_audience = exists(
            select(Notice.id).where(base_notice, Notice.audience_type == "TEACHER")
        )
        all_audience = exists(
            select(Notice.id).where(base_notice, Notice.audience_type == "ALL")
        )
        tenant_wide = exists(
            select(Notice.id).where(
                base_notice,
                Notice.audience_type.in_(("TEACHER", "ALL")),
                _notice_has_no_class_targets(),
            )
        )
        scope_parts = [_notice_target_matches_scope(scope) for scope in viewer_context.scopes]
        scoped_audience = false()
        if scope_parts:
            scoped_audience = exists(
                select(Notice.id).where(
                    base_notice,
                    Notice.audience_type.in_(("STUDENT", "ALL")),
                    or_(_notice_has_no_class_targets(), or_(*scope_parts)),
                )
            )
        return and_(
            UserNotification.module == "notice",
            or_(teacher_audience, all_audience, tenant_wide, scoped_audience),
        )

    if viewer_context.kind in ("student", "parent"):
        scope_parts = [_notice_target_matches_scope(scope) for scope in viewer_context.scopes]
        tenant_wide = exists(
            select(Notice.id).where(
                base_notice,
                Notice.audience_type.in_(("STUDENT", "ALL")),
                _notice_has_no_class_targets(),
            )
        )
        scoped = false()
        if scope_parts:
            scoped = exists(
                select(Notice.id).where(
                    base_notice,
                    Notice.audience_type.in_(("STUDENT", "ALL")),
                    or_(*scope_parts),
                )
            )
        return and_(
            UserNotification.module == "notice",
            or_(tenant_wide, scoped),
        )

    return false()


def _syllabus_entity_visible_clause(
    *,
    tenant_id: int,
    viewer_context: HomeworkViewerContext,
) -> object:
    if viewer_context.kind == "teacher" and not viewer_context.scopes:
        # Delivered syllabus rows for teachers without assignment scope (RBAC-only teachers).
        return UserNotification.module == "syllabus"

    scoped_class_ids = sorted({scope.class_id for scope in viewer_context.scopes})
    if not scoped_class_ids:
        return false()
    return and_(
        UserNotification.module == "syllabus",
        exists(
            select(Syllabus.id).where(
                Syllabus.id == UserNotification.entity_id,
                Syllabus.tenant_id == tenant_id,
                Syllabus.is_deleted == False,  # noqa: E712
                Syllabus.class_id.in_(scoped_class_ids),
            )
        ),
    )


def apply_inbox_entity_visibility(
    query: Query,
    *,
    tenant_id: int,
    viewer_context: HomeworkViewerContext | None,
) -> Query:
    """
    Restrict notice/syllabus inbox rows to the viewer's class scope.

    Admin-like viewers see all rows. Tenant-wide modules (holiday/exam/general)
    are never filtered here.
    """
    if viewer_context is None or viewer_context.kind == "admin":
        return query
    if not is_notice_consumer(viewer_context):
        return query

    passthrough = or_(
        UserNotification.module.in_(_TENANT_WIDE_MODULES),
        UserNotification.entity_id.is_(None),
        ~UserNotification.module.in_(("notice", "syllabus")),
    )
    scoped = or_(
        _notice_entity_visible_clause(tenant_id=tenant_id, viewer_context=viewer_context),
        _syllabus_entity_visible_clause(tenant_id=tenant_id, viewer_context=viewer_context),
    )
    return query.filter(or_(passthrough, scoped))


def apply_exclude_self_created(
    query: Query,
    *,
    tenant_id: int,
    user_id: int,
) -> Query:
    """
    Hide inbox rows for notice/syllabus/holiday entities authored by the viewer.

    Creators still receive other users' notifications; only their own items are suppressed.
    """
    lifecycle = aliased(UserNotification)

    notice_self = and_(
        UserNotification.module == "notice",
        UserNotification.entity_id.isnot(None),
        exists(
            select(Notice.id).where(
                Notice.id == UserNotification.entity_id,
                Notice.tenant_id == tenant_id,
                Notice.is_deleted == False,  # noqa: E712
                Notice.created_by == user_id,
            )
        ),
    )
    syllabus_self = and_(
        UserNotification.module == "syllabus",
        UserNotification.entity_id.isnot(None),
        exists(
            select(Syllabus.id).where(
                Syllabus.id == UserNotification.entity_id,
                Syllabus.tenant_id == tenant_id,
                Syllabus.is_deleted == False,  # noqa: E712
                Syllabus.created_by == user_id,
            )
        ),
    )
    holiday_meta_self = and_(
        UserNotification.module.in_(("holiday", "exam")),
        UserNotification.entity_id.isnot(None),
        exists(
            select(Holiday.id).where(
                Holiday.id == UserNotification.entity_id,
                Holiday.tenant_id == tenant_id,
                Holiday.description.like(f'%"created_by_user_id":{int(user_id)}%'),
            )
        ),
    )
    holiday_lifecycle_self = and_(
        UserNotification.module.in_(("holiday", "exam")),
        UserNotification.entity_id.isnot(None),
        exists(
            select(lifecycle.id).where(
                lifecycle.tenant_id == tenant_id,
                lifecycle.entity_id == UserNotification.entity_id,
                lifecycle.module == "holiday",
                lifecycle.kind == "general",
                lifecycle.created_by == user_id,
            )
        ),
    )
    holiday_inbox_self = and_(
        UserNotification.module == "holiday",
        UserNotification.kind == "general",
        UserNotification.user_id == user_id,
        UserNotification.created_by == user_id,
    )

    authored = or_(
        notice_self,
        syllabus_self,
        holiday_meta_self,
        holiday_lifecycle_self,
        holiday_inbox_self,
    )
    return query.filter(~authored)


# Audience token → role code/name fragments used when resolving `to`
_AUDIENCE_ROLE_CODES: dict[str, set[str]] = {
    "ALL": set(),
    "TEACHER": {"teacher", "teachers"},
    "STUDENT": {"student", "students", "parent", "parents"},
    "ADMIN": {
        "admin",
        "school_admin",
        "tenant_admin",
        "schooladmin",
        "tenantadmin",
    },
}


def get_settings(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
) -> Optional[UserNotificationSettings]:
    return (
        db.query(UserNotificationSettings)
        .filter(
            UserNotificationSettings.tenant_id == tenant_id,
            UserNotificationSettings.user_id == user_id,
        )
        .first()
    )


def get_or_create_settings(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
) -> UserNotificationSettings:
    existing = get_settings(db, tenant_id=tenant_id, user_id=user_id)
    if existing:
        return existing

    row = UserNotificationSettings(
        tenant_id=tenant_id,
        user_id=user_id,
        syllabus_enabled=True,
        holiday_enabled=True,
        notice_enabled=True,
        exam_enabled=True,
        created_at=datetime.utcnow(),
        created_by=user_id,
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        existing = get_settings(db, tenant_id=tenant_id, user_id=user_id)
        if existing:
            return existing
        raise


def update_settings(
    db: Session,
    *,
    row: UserNotificationSettings,
    syllabus: Optional[bool],
    holiday: Optional[bool],
    notice: Optional[bool],
    exam: Optional[bool],
    user_id: int,
) -> UserNotificationSettings:
    if syllabus is not None:
        row.syllabus_enabled = syllabus
    if holiday is not None:
        row.holiday_enabled = holiday
    if notice is not None:
        row.notice_enabled = notice
    if exam is not None:
        row.exam_enabled = exam
    row.updated_at = datetime.utcnow()
    row.updated_by = user_id
    db.commit()
    db.refresh(row)
    return row


def apply_fee_due_schedule_visibility(
    query: Query,
    *,
    fee_reminder_enabled: bool = True,
    fee_day_enabled: bool = True,
) -> Query:
    """Hide scheduled fee due/overdue inbox rows when that event is turned off.

    Keys look like ``fee:{installment_id}:day|reminder:{date}``.
    Payment lifecycle keys (``fee:pending|approved|rejected``) stay visible.
    """
    if not fee_day_enabled:
        query = query.filter(~UserNotification.source_key.like("fee:%:day:%"))
    if not fee_reminder_enabled:
        query = query.filter(~UserNotification.source_key.like("fee:%:reminder:%"))
    return query


def list_notifications(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    enabled_modules: Sequence[str],
    page: int = 0,
    size: int = 50,
    viewer_context: HomeworkViewerContext | None = None,
    fee_reminder_enabled: bool = True,
    fee_day_enabled: bool = True,
) -> Tuple[List[UserNotification], int]:
    if not enabled_modules:
        return [], 0

    query = db.query(UserNotification).filter(
        UserNotification.tenant_id == tenant_id,
        UserNotification.user_id == user_id,
        UserNotification.is_deleted == False,  # noqa: E712
        UserNotification.module.in_(list(enabled_modules)),
    )
    query = apply_fee_due_schedule_visibility(
        query,
        fee_reminder_enabled=fee_reminder_enabled,
        fee_day_enabled=fee_day_enabled,
    )
    query = apply_inbox_entity_visibility(
        query, tenant_id=tenant_id, viewer_context=viewer_context
    )
    query = apply_exclude_self_created(query, tenant_id=tenant_id, user_id=user_id)
    total = query.count()
    rows = (
        query.order_by(UserNotification.created_at.desc(), UserNotification.id.desc())
        .offset(page * size)
        .limit(size)
        .all()
    )
    return rows, total


def count_unread(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    enabled_modules: Sequence[str],
    viewer_context: HomeworkViewerContext | None = None,
    fee_reminder_enabled: bool = True,
    fee_day_enabled: bool = True,
) -> int:
    if not enabled_modules:
        return 0
    query = db.query(UserNotification).filter(
        UserNotification.tenant_id == tenant_id,
        UserNotification.user_id == user_id,
        UserNotification.is_deleted == False,  # noqa: E712
        UserNotification.is_read == False,  # noqa: E712
        UserNotification.module.in_(list(enabled_modules)),
    )
    query = apply_fee_due_schedule_visibility(
        query,
        fee_reminder_enabled=fee_reminder_enabled,
        fee_day_enabled=fee_day_enabled,
    )
    query = apply_inbox_entity_visibility(
        query, tenant_id=tenant_id, viewer_context=viewer_context
    )
    query = apply_exclude_self_created(query, tenant_id=tenant_id, user_id=user_id)
    return query.count()


def get_notification(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    notification_id: int,
) -> Optional[UserNotification]:
    return (
        db.query(UserNotification)
        .filter(
            UserNotification.id == notification_id,
            UserNotification.tenant_id == tenant_id,
            UserNotification.user_id == user_id,
            UserNotification.is_deleted == False,  # noqa: E712
        )
        .first()
    )


def mark_as_read(
    db: Session,
    *,
    row: UserNotification,
) -> Tuple[UserNotification, bool]:
    if row.is_read:
        return row, True
    row.is_read = True
    row.read_at = datetime.utcnow()
    db.commit()
    db.refresh(row)
    return row, False


def mark_module_as_read(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    module: str,
) -> int:
    """Mark all unread inbox rows for one module as read. Returns rows updated."""
    now = datetime.utcnow()
    rows = (
        db.query(UserNotification)
        .filter(
            UserNotification.tenant_id == tenant_id,
            UserNotification.user_id == user_id,
            UserNotification.module == module,
            UserNotification.is_deleted == False,  # noqa: E712
            UserNotification.is_read == False,  # noqa: E712
        )
        .all()
    )
    if not rows:
        return 0
    for row in rows:
        row.is_read = True
        row.read_at = now
    db.commit()
    return len(rows)


def existing_source_keys(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    source_keys: Sequence[str],
) -> set[str]:
    if not source_keys:
        return set()
    rows = (
        db.query(UserNotification.source_key)
        .filter(
            UserNotification.tenant_id == tenant_id,
            UserNotification.user_id == user_id,
            UserNotification.source_key.in_(list(source_keys)),
            UserNotification.is_deleted == False,  # noqa: E712
        )
        .all()
    )
    return {str(r[0]) for r in rows}


def user_ids_already_having_source_key(
    db: Session,
    *,
    tenant_id: int,
    user_ids: Sequence[int],
    source_key: str,
) -> set[int]:
    """Users among user_ids that already have an inbox row for source_key."""
    if not user_ids or not (source_key or "").strip():
        return set()
    rows = (
        db.query(UserNotification.user_id)
        .filter(
            UserNotification.tenant_id == tenant_id,
            UserNotification.user_id.in_([int(u) for u in user_ids]),
            UserNotification.source_key == source_key.strip()[:120],
            UserNotification.is_deleted == False,  # noqa: E712
        )
        .all()
    )
    return {int(r[0]) for r in rows}


def filter_user_ids_by_module_setting(
    db: Session,
    *,
    tenant_id: int,
    user_ids: Sequence[int],
    module: str,
) -> List[int]:
    """
    Keep users for whom the module is enabled.

    No settings row → defaults enabled (same as get_or_create_settings).
    """
    if not user_ids:
        return []
    mod = (module or "general").strip().lower()
    if mod not in ("syllabus", "holiday", "notice", "exam"):
        return [int(u) for u in user_ids]

    column_map = {
        "syllabus": UserNotificationSettings.syllabus_enabled,
        "holiday": UserNotificationSettings.holiday_enabled,
        "notice": UserNotificationSettings.notice_enabled,
        "exam": UserNotificationSettings.exam_enabled,
    }
    col = column_map[mod]
    uid_list = [int(u) for u in user_ids]
    disabled = {
        int(r[0])
        for r in (
            db.query(UserNotificationSettings.user_id)
            .filter(
                UserNotificationSettings.tenant_id == tenant_id,
                UserNotificationSettings.user_id.in_(uid_list),
                col == False,  # noqa: E712
            )
            .all()
        )
    }
    return [u for u in uid_list if u not in disabled]


def get_schedule_config(
    db: Session,
    *,
    tenant_id: int,
) -> Optional[TenantNotificationScheduleConfig]:
    return (
        db.query(TenantNotificationScheduleConfig)
        .filter(TenantNotificationScheduleConfig.tenant_id == tenant_id)
        .first()
    )


def get_or_create_schedule_config(
    db: Session,
    *,
    tenant_id: int,
    created_by: Optional[int] = None,
) -> TenantNotificationScheduleConfig:
    existing = get_schedule_config(db, tenant_id=tenant_id)
    if existing:
        return existing
    row = TenantNotificationScheduleConfig(
        tenant_id=tenant_id,
        holiday_reminder_enabled=True,
        holiday_reminder_days_before=1,
        holiday_day_enabled=True,
        holiday_push_enabled=True,
        exam_reminder_enabled=True,
        exam_reminder_days_before=1,
        exam_day_enabled=True,
        exam_push_enabled=True,
        fee_reminder_enabled=True,
        fee_reminder_days_before=1,
        fee_day_enabled=True,
        fee_push_enabled=True,
        created_at=datetime.utcnow(),
        created_by=created_by,
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        existing = get_schedule_config(db, tenant_id=tenant_id)
        if existing:
            return existing
        raise


def update_schedule_config(
    db: Session,
    *,
    row: TenantNotificationScheduleConfig,
    holiday_reminder_enabled: Optional[bool] = None,
    holiday_reminder_days_before: Optional[int] = None,
    holiday_day_enabled: Optional[bool] = None,
    holiday_push_enabled: Optional[bool] = None,
    exam_reminder_enabled: Optional[bool] = None,
    exam_reminder_days_before: Optional[int] = None,
    exam_day_enabled: Optional[bool] = None,
    exam_push_enabled: Optional[bool] = None,
    fee_reminder_enabled: Optional[bool] = None,
    fee_reminder_days_before: Optional[int] = None,
    fee_day_enabled: Optional[bool] = None,
    fee_push_enabled: Optional[bool] = None,
    updated_by: Optional[int] = None,
) -> TenantNotificationScheduleConfig:
    if holiday_reminder_enabled is not None:
        row.holiday_reminder_enabled = holiday_reminder_enabled
    if holiday_reminder_days_before is not None:
        row.holiday_reminder_days_before = int(holiday_reminder_days_before)
    if holiday_day_enabled is not None:
        row.holiday_day_enabled = holiday_day_enabled
    if holiday_push_enabled is not None:
        row.holiday_push_enabled = holiday_push_enabled
    if exam_reminder_enabled is not None:
        row.exam_reminder_enabled = exam_reminder_enabled
    if exam_reminder_days_before is not None:
        row.exam_reminder_days_before = int(exam_reminder_days_before)
    if exam_day_enabled is not None:
        row.exam_day_enabled = exam_day_enabled
    if exam_push_enabled is not None:
        row.exam_push_enabled = exam_push_enabled
    if fee_reminder_enabled is not None:
        row.fee_reminder_enabled = fee_reminder_enabled
    if fee_reminder_days_before is not None:
        row.fee_reminder_days_before = int(fee_reminder_days_before)
    if fee_day_enabled is not None:
        row.fee_day_enabled = fee_day_enabled
    if fee_push_enabled is not None:
        row.fee_push_enabled = fee_push_enabled
    row.updated_at = datetime.utcnow()
    row.updated_by = updated_by
    db.commit()
    db.refresh(row)
    return row


def list_active_tenant_ids(db: Session) -> List[int]:
    rows = (
        db.query(Tenant.id)
        .filter(
            Tenant.is_deleted == False,  # noqa: E712
            Tenant.is_active == True,  # noqa: E712
        )
        .all()
    )
    return [int(r[0]) for r in rows]


def bulk_insert_notifications(
    db: Session,
    *,
    rows: List[UserNotification],
) -> Tuple[int, List[int]]:
    """
    Insert inbox rows, tolerating unique source_key conflicts.

    Returns (created_count, delivered_user_ids).
    """
    if not rows:
        return 0, []
    db.add_all(rows)
    try:
        db.commit()
        return len(rows), [int(r.user_id) for r in rows]
    except IntegrityError:
        db.rollback()
        created = 0
        delivered: List[int] = []
        for row in rows:
            db.add(row)
            try:
                db.commit()
                created += 1
                delivered.append(int(row.user_id))
            except IntegrityError:
                db.rollback()
        return created, delivered


def insert_notification(
    db: Session,
    *,
    tenant_id: int,
    sender: str,
    recipient: str,
    subject: str,
    body: str,
    created_by: Optional[int],
) -> Notification:
    """Persist the canonical notifications row (From / To / Subject / Body)."""
    row = Notification(
        tenant_id=tenant_id,
        sender=sender,
        recipient=recipient,
        subject=subject,
        body=body,
        created_at=datetime.utcnow(),
        created_by=created_by,
        is_deleted=False,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def resolve_recipient_user_ids(
    db: Session,
    *,
    tenant_id: int,
    to: str,
) -> List[int]:
    """
    Resolve `to` into tenant user ids.

    Supported:
    - ALL / * → all active tenant users
    - TEACHER | STUDENT | ADMIN → RBAC role code/name (+ legacy admin roles)
    - comma-separated user ids (e.g. 1,2,3)
    - other strings → all active tenant users (school-wide default)
    """
    raw = (to or "").strip()
    if not raw:
        return []

    token = raw.upper()

    # Explicit user id list
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if parts and all(p.isdigit() for p in parts):
        ids = [int(p) for p in parts]
        rows = (
            db.query(User.id)
            .filter(
                User.tenant_id == tenant_id,
                User.is_deleted == False,  # noqa: E712
                User.is_active == True,  # noqa: E712
                User.id.in_(ids),
            )
            .all()
        )
        return [int(r[0]) for r in rows]

    base_q = db.query(User).filter(
        User.tenant_id == tenant_id,
        User.is_deleted == False,  # noqa: E712
        User.is_active == True,  # noqa: E712
    )

    if token in ("ALL", "*"):
        return [int(u.id) for u in base_q.all()]

    codes = _AUDIENCE_ROLE_CODES.get(token)
    if codes is None:
        # Unknown audience label → school-wide
        return [int(u.id) for u in base_q.all()]

    # Prefer RBAC role matching
    matched_role_ids: set[int] = set()
    role_rows = (
        db.query(Role.id, Role.code, Role.name)
        .filter(
            Role.is_deleted == False,  # noqa: E712
            Role.is_active == True,  # noqa: E712
        )
        .all()
    )
    for rid, code, name in role_rows:
        c = (code or "").strip().lower().replace(" ", "_")
        n = (name or "").strip().lower()
        for needle in codes:
            if needle == c or needle in c or needle in n:
                matched_role_ids.add(int(rid))
                break

    role_uid_set: set[int] = set()
    if matched_role_ids:
        user_ids_from_roles = (
            db.query(user_roles.c.user_id)
            .filter(user_roles.c.role_id.in_(matched_role_ids))
            .all()
        )
        role_uid_set = {int(r[0]) for r in user_ids_from_roles}

    admin_users: set[int] = set()
    if token == "ADMIN":
        admin_users = {
            int(u.id)
            for u in base_q.all()
            if u.role in (UserRole.ADMIN, UserRole.TENANT_ADMIN)
        }

    tenant_uids = {int(u.id) for u in base_q.all()}
    result = (role_uid_set | admin_users) & tenant_uids
    return sorted(result)


def resolve_notice_recipient_user_ids(
    db: Session,
    *,
    tenant_id: int,
    audience: str,
    targets: Sequence[dict] | None = None,
) -> List[int]:
    """
    Resolve notice recipients including class-scoped students and assigned teachers.
    """
    aud = (audience or "ALL").strip().upper()
    scoped_targets = [t for t in (targets or []) if t.get("class_id") is not None]
    user_ids: set[int] = set()

    if aud in ("STUDENT", "ALL") and scoped_targets:
        user_ids.update(
            resolve_student_user_ids_for_notice_targets(
                db,
                tenant_id=tenant_id,
                targets=list(scoped_targets),
            )
        )
        user_ids.update(
            resolve_teacher_user_ids_for_class_scope(
                db,
                tenant_id=tenant_id,
                targets=list(scoped_targets),
            )
        )

    if aud in ("TEACHER", "ALL"):
        user_ids.update(resolve_recipient_user_ids(db, tenant_id=tenant_id, to="TEACHER"))
        if not scoped_targets:
            user_ids.update(
                resolve_teacher_user_ids_for_class_scope(db, tenant_id=tenant_id)
            )

    if aud == "ALL" and not scoped_targets:
        user_ids.update(resolve_recipient_user_ids(db, tenant_id=tenant_id, to="ALL"))

    if user_ids:
        return sorted(user_ids)

    if aud in ("STUDENT", "ALL") and scoped_targets:
        return resolve_recipient_user_ids(db, tenant_id=tenant_id, to=aud)

    return resolve_recipient_user_ids(db, tenant_id=tenant_id, to=aud)


def resolve_syllabus_recipient_user_ids(
    db: Session,
    *,
    tenant_id: int,
    class_id: int | None,
) -> List[int]:
    """Notify teachers and students linked to the syllabus class."""
    user_ids: set[int] = set()
    if class_id is not None:
        targets = [{"class_id": int(class_id)}]
        user_ids.update(
            resolve_student_user_ids_for_notice_targets(
                db, tenant_id=tenant_id, targets=targets
            )
        )
        user_ids.update(
            resolve_teacher_user_ids_for_class_scope(
                db, tenant_id=tenant_id, class_ids=[int(class_id)]
            )
        )
    user_ids.update(resolve_recipient_user_ids(db, tenant_id=tenant_id, to="TEACHER"))
    return sorted(user_ids)


def resolve_holiday_recipient_user_ids(
    db: Session,
    *,
    tenant_id: int,
    audience: str,
    class_ids: Sequence[int] | None = None,
    division_ids: Sequence[int] | None = None,
) -> List[int]:
    """Resolve holiday recipients for audience + optional class/division scope."""
    aud = (audience or "TEACHER").strip().upper()
    c_ids = [int(x) for x in (class_ids or []) if x is not None]
    d_ids = [int(x) for x in (division_ids or []) if x is not None]
    user_ids: set[int] = set()

    if aud in ("STUDENT", "ALL") and (c_ids or d_ids):
        targets = []
        if c_ids and d_ids:
            for class_id in c_ids:
                for division_id in d_ids:
                    targets.append({"class_id": class_id, "division_id": division_id})
        elif c_ids:
            targets = [{"class_id": class_id} for class_id in c_ids]
        else:
            targets = [{"division_id": division_id} for division_id in d_ids]
        user_ids.update(
            resolve_student_user_ids_for_notice_targets(
                db, tenant_id=tenant_id, targets=targets
            )
        )
        user_ids.update(
            resolve_teacher_user_ids_for_class_scope(
                db,
                tenant_id=tenant_id,
                class_ids=c_ids,
                division_ids=d_ids,
                targets=targets,
            )
        )

    if aud in ("TEACHER", "ALL"):
        user_ids.update(resolve_recipient_user_ids(db, tenant_id=tenant_id, to="TEACHER"))
        if c_ids or d_ids:
            user_ids.update(
                resolve_teacher_user_ids_for_class_scope(
                    db,
                    tenant_id=tenant_id,
                    class_ids=c_ids,
                    division_ids=d_ids,
                )
            )
        elif aud == "TEACHER":
            user_ids.update(
                resolve_teacher_user_ids_for_class_scope(db, tenant_id=tenant_id)
            )

    if aud == "ALL" and not c_ids and not d_ids:
        user_ids.update(resolve_recipient_user_ids(db, tenant_id=tenant_id, to="ALL"))

    if user_ids:
        return sorted(user_ids)

    return resolve_recipient_user_ids(db, tenant_id=tenant_id, to=aud)


def create_user_inbox_rows(
    db: Session,
    *,
    tenant_id: int,
    user_ids: Sequence[int],
    subject: str,
    body: str,
    module: str,
    notification_id: int,
    created_by: Optional[int],
    source_key: Optional[str] = None,
    entity_id: Optional[int] = None,
    kind: str = "general",
) -> Tuple[int, List[int]]:
    """
    Fan-out canonical notification to per-user inbox rows.

    When `source_key` is provided (entity lifecycle keys shared with materialization),
    the same key is used for every recipient so unique (tenant, user, source_key)
    dedupes eager create against lazy materialize. Without it, falls back to
    notif:{notification_id}:user:{uid} for generic API creates.

    Returns (created_count, delivered_user_ids) — only newly inserted recipients.
    """
    if not user_ids:
        return 0, []
    module_key = module if module in VALID_MODULES else "general"
    kind_key = (kind or "general").strip().lower()
    if kind_key not in ("reminder", "day", "general"):
        kind_key = "general"
    rows: List[UserNotification] = []
    now = datetime.utcnow()
    entity = int(entity_id) if entity_id is not None else int(notification_id)
    for uid in user_ids:
        key = (source_key or "").strip() or f"notif:{notification_id}:user:{uid}"
        rows.append(
            UserNotification(
                tenant_id=tenant_id,
                user_id=int(uid),
                module=module_key,
                title=subject[:255],
                message=body,
                kind=kind_key,
                is_read=False,
                source_key=key[:120],
                entity_id=entity,
                created_at=now,
                created_by=created_by,
                is_deleted=False,
            )
        )
    return bulk_insert_notifications(db, rows=rows)


def get_device_token_by_fcm(
    db: Session,
    *,
    fcm_token: str,
) -> Optional[UserDeviceToken]:
    return (
        db.query(UserDeviceToken)
        .filter(UserDeviceToken.fcm_token == fcm_token)
        .first()
    )


def upsert_device_token(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    fcm_token: str,
    platform: str,
    created_by: Optional[int],
) -> UserDeviceToken:
    """
    Register or refresh an FCM token.

    Unique on fcm_token: re-registration updates owner/platform and reactivates.
    """
    now = datetime.utcnow()
    existing = get_device_token_by_fcm(db, fcm_token=fcm_token)
    if existing:
        existing.tenant_id = tenant_id
        existing.user_id = user_id
        existing.platform = platform
        existing.is_active = True
        existing.updated_at = now
        existing.updated_by = created_by
        db.commit()
        db.refresh(existing)
        return existing

    row = UserDeviceToken(
        tenant_id=tenant_id,
        user_id=user_id,
        fcm_token=fcm_token,
        platform=platform,
        is_active=True,
        created_at=now,
        created_by=created_by,
    )
    db.add(row)
    try:
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        db.rollback()
        existing = get_device_token_by_fcm(db, fcm_token=fcm_token)
        if existing:
            existing.tenant_id = tenant_id
            existing.user_id = user_id
            existing.platform = platform
            existing.is_active = True
            existing.updated_at = now
            existing.updated_by = created_by
            db.commit()
            db.refresh(existing)
            return existing
        raise


def list_active_tokens_for_users(
    db: Session,
    *,
    tenant_id: int,
    user_ids: Sequence[int],
) -> List[UserDeviceToken]:
    if not user_ids:
        return []
    return (
        db.query(UserDeviceToken)
        .filter(
            UserDeviceToken.tenant_id == tenant_id,
            UserDeviceToken.user_id.in_(list(user_ids)),
            UserDeviceToken.is_active == True,  # noqa: E712
        )
        .all()
    )


def deactivate_device_tokens(
    db: Session,
    *,
    fcm_tokens: Sequence[str],
) -> int:
    """Mark invalid / unregistered FCM tokens inactive."""
    tokens = [t for t in fcm_tokens if t]
    if not tokens:
        return 0
    now = datetime.utcnow()
    rows = (
        db.query(UserDeviceToken)
        .filter(UserDeviceToken.fcm_token.in_(tokens))
        .all()
    )
    for row in rows:
        row.is_active = False
        row.updated_at = now
    if rows:
        db.commit()
    return len(rows)
