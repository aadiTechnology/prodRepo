"""Service: in-app notification list, mark-read, settings, and source materialization."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import List, Optional, Sequence

from sqlalchemy import or_
from sqlalchemy.orm import Session


from app.core.exceptions import NotFoundException, ValidationException
from app.core.logging_config import get_logger
from app.models.holiday import Holiday
from app.models.notice import Notice
from app.models.notification import UserNotification
from app.models.syllabus import Syllabus
from app.repositories import notification_repository as repo
from app.repositories import homework_repository
from app.schemas.notification_schema import (
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    NotificationCountResponse,
    NotificationCreateRequest,
    NotificationCreateResponse,
    NotificationListResponse,
    NotificationMarkReadResponse,
    NotificationModuleMarkReadResponse,
    NotificationResponse,
    NotificationScheduleConfigResponse,
    NotificationScheduleConfigUpdateRequest,
    NotificationScheduleProcessResponse,
    NotificationSettingsResponse,
    NotificationSettingsUpdateRequest,
    ScheduleModuleConfig,
)
from app.services import fcm_service
from app.services.homework_access import HomeworkViewerContext, resolve_homework_viewer_context
from app.repositories import notice_repository
from app.utils.holiday_storage import unpack_holiday_description

logger = get_logger(__name__)

VALID_MODULES = ("syllabus", "holiday", "notice", "exam", "general")
VALID_PLATFORMS = ("android", "ios", "web")
# Lookback window when materializing recent notice / syllabus events
_MATERIALIZE_LOOKBACK_DAYS = 14
_MAX_SOURCE_ITEMS = 25

# Lifecycle / materialization events that share one source_key scheme
_ENTITY_EVENTS = frozenset({"created", "updated", "deleted", "published", "day", "reminder"})


def _require_tenant(tenant_id: Optional[int]) -> int:
    if tenant_id is None:
        raise ValidationException("Notifications require a school (tenant) context")
    return int(tenant_id)


def _resolve_viewer_context(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    email: str,
    legacy_role: object,
) -> HomeworkViewerContext:
    """Class/role scope for filtering notice and syllabus inbox rows."""
    teacher_id = homework_repository._resolve_teacher_id(db, tenant_id, user_id)
    ctx = resolve_homework_viewer_context(
        db,
        tenant_id=tenant_id,
        user_id=user_id,
        email=email,
        legacy_role=legacy_role,
        teacher_id=teacher_id,
    )
    if ctx.kind in ("student", "parent"):
        return HomeworkViewerContext(
            kind=ctx.kind,
            scopes=ctx.scopes,
            published_only=True,
        )
    if ctx.kind == "teacher":
        return HomeworkViewerContext(
            kind=ctx.kind,
            scopes=ctx.scopes,
            published_only=True,
        )
    return ctx


def _scoped_class_ids(viewer_context: HomeworkViewerContext | None) -> set[int] | None:
    if viewer_context is None or viewer_context.kind == "admin":
        return None
    return {scope.class_id for scope in viewer_context.scopes}


def _holiday_authored_by_user(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    holiday: Holiday,
) -> bool:
    _, _, _, _, _, creator_id = unpack_holiday_description(holiday.description)
    if creator_id is not None and int(creator_id) == int(user_id):
        return True
    actor = (
        db.query(UserNotification.created_by)
        .filter(
            UserNotification.tenant_id == tenant_id,
            UserNotification.module == "holiday",
            UserNotification.entity_id == holiday.id,
            UserNotification.kind == "general",
        )
        .limit(1)
        .scalar()
    )
    return actor is not None and int(actor) == int(user_id)


def _notice_visible_to_viewer(
    db: Session,
    *,
    tenant_id: int,
    notice_id: int,
    viewer_context: HomeworkViewerContext | None,
) -> bool:
    if viewer_context is None or viewer_context.kind == "admin":
        return True
    from app.services.notice_service import _consumer_can_view_notice

    row = notice_repository.get_notice_by_id(
        db, tenant_id=tenant_id, notice_id=notice_id
    )
    if not row:
        return False
    targets = notice_repository.get_notice_targets(db, notice_id=notice_id)
    return _consumer_can_view_notice(row, targets, viewer_context)


def entity_source_key(
    module: str,
    entity_id: int,
    event: str = "created",
    *,
    day: Optional[date] = None,
    notification_id: Optional[int] = None,
) -> str:
    """
    Shared source_key for eager create and lazy materialization.

    Stable once-only events (created / published): module:entity_id[:event]
      - created → module:entity_id  (aligns materialize of new notice/syllabus)
      - published → module:entity_id:published
    Repeatable events (updated / deleted): append notification id for uniqueness
    under UQ(tenant, user, source_key).
    Calendar reminders: module:entity_id:day|reminder:YYYY-MM-DD
    """
    mod = (module or "general").strip().lower()
    if mod not in VALID_MODULES:
        mod = "general"
    eid = int(entity_id)
    ev = (event or "created").strip().lower()
    if ev not in _ENTITY_EVENTS:
        ev = "created"

    if ev in ("day", "reminder"):
        d = day.isoformat() if day is not None else date.today().isoformat()
        return f"{mod}:{eid}:{ev}:{d}"

    if ev == "created":
        # Primary key shared with notice/syllabus materialization
        return f"{mod}:{eid}"

    if ev == "published":
        return f"{mod}:{eid}:published"

    # updated / deleted — unique per notification master row so repeats are allowed
    if notification_id is not None:
        return f"{mod}:{eid}:{ev}:{int(notification_id)}"
    return f"{mod}:{eid}:{ev}"


def _infer_module(subject: str, from_: str) -> str:
    """Infer settings-module key from subject/from text (no extra API fields)."""
    text = f"{subject} {from_}".lower()
    for module in ("syllabus", "holiday", "notice", "exam"):
        if module in text:
            return module
    return "general"


def _settings_to_response(row) -> NotificationSettingsResponse:
    return NotificationSettingsResponse(
        syllabus=bool(row.syllabus_enabled),
        holiday=bool(row.holiday_enabled),
        notice=bool(row.notice_enabled),
        exam=bool(row.exam_enabled),
    )


def _enabled_modules_from_settings(row) -> List[str]:
    result: List[str] = ["general"]  # always show generic creates
    if row.syllabus_enabled:
        result.append("syllabus")
    if row.holiday_enabled:
        result.append("holiday")
    if row.notice_enabled:
        result.append("notice")
    if row.exam_enabled:
        result.append("exam")
    return result


def create_notification(
    db: Session,
    *,
    tenant_id: Optional[int],
    from_: str,
    to: str,
    subject: str,
    body: str,
    created_by: Optional[int] = None,
    module: Optional[str] = None,
    entity_id: Optional[int] = None,
    source_key: Optional[str] = None,
    event: Optional[str] = None,
    kind: Optional[str] = None,
    send_push: bool = True,
    recipient_user_ids: Optional[Sequence[int]] = None,
    filter_user_module_settings: bool = False,
    notice_targets: Optional[Sequence[dict]] = None,
    syllabus_class_id: Optional[int] = None,
    holiday_class_ids: Optional[Sequence[int]] = None,
    holiday_division_ids: Optional[Sequence[int]] = None,
) -> NotificationCreateResponse:
    """
    Reusable Notification Create API for any module.

    Only From / To / Subject / Body are required content fields.
    Optional module/entity_id/event (or explicit source_key) align inbox
    source_keys with materialization so create does not duplicate on list.

    Persists to `notifications`, fans out to `user_notifications` for the in-app
    inbox, then best-effort FCM push to registered device tokens (only for newly
    inserted recipients). For holiday/exam modules, FCM is also gated by the tenant
    schedule config push_enabled flags. FCM failures never fail this create.
    """
    tid = _require_tenant(tenant_id)

    sender = (from_ or "").strip()
    recipient = (to or "").strip()
    subj = (subject or "").strip()
    msg = (body or "").strip()
    logger.info(
        "[push-diag] notification requested tenant=%s module=%s event=%s entity_id=%s "
        "audience=%s actor_user_id=%s send_push=%s",
        tid,
        (module or "").strip().lower() or "(infer)",
        event,
        entity_id,
        recipient,
        created_by,
        send_push,
    )

    if not sender:
        raise ValidationException("from is required")
    if not recipient:
        raise ValidationException("to is required")
    if not subj:
        raise ValidationException("subject is required")
    if not msg:
        raise ValidationException("body is required")

    # 1) Canonical table — single source of truth for push/Firebase workers
    master = repo.insert_notification(
        db,
        tenant_id=tid,
        sender=sender,
        recipient=recipient,
        subject=subj,
        body=msg,
        created_by=created_by,
    )

    # 2) Resolve audience → users and fan-out inbox rows (never notify the author)
    module_key = (module or "").strip().lower() if module else _infer_module(subj, sender)
    if module_key not in VALID_MODULES:
        module_key = _infer_module(subj, sender)

    if recipient_user_ids is not None:
        user_ids = [int(u) for u in recipient_user_ids]
    elif module_key == "notice":
        user_ids = repo.resolve_notice_recipient_user_ids(
            db,
            tenant_id=tid,
            audience=recipient,
            targets=list(notice_targets or []),
        )
    elif module_key == "syllabus":
        user_ids = repo.resolve_syllabus_recipient_user_ids(
            db,
            tenant_id=tid,
            class_id=int(syllabus_class_id) if syllabus_class_id is not None else None,
        )
    elif module_key == "holiday":
        user_ids = repo.resolve_holiday_recipient_user_ids(
            db,
            tenant_id=tid,
            audience=recipient,
            class_ids=list(holiday_class_ids or []),
            division_ids=list(holiday_division_ids or []),
        )
    else:
        user_ids = repo.resolve_recipient_user_ids(db, tenant_id=tid, to=recipient)
    resolved_count = len(user_ids)
    if created_by is not None:
        actor_id = int(created_by)
        user_ids = [uid for uid in user_ids if int(uid) != actor_id]
        logger.info(
            "[push-diag] actor excluded from push recipients actor_user_id=%s "
            "resolved_count=%s after_exclude_count=%s notification will not go to the deleter",
            actor_id,
            resolved_count,
            len(user_ids),
        )

    if filter_user_module_settings and user_ids:
        user_ids = repo.filter_user_ids_by_module_setting(
            db, tenant_id=tid, user_ids=user_ids, module=module_key
        )

    inbox_source_key = (source_key or "").strip() or None
    inbox_entity_id = int(entity_id) if entity_id is not None else None
    if not inbox_source_key and inbox_entity_id is not None:
        # Build key after master insert so updated/deleted can embed notification id
        inbox_source_key = entity_source_key(
            module_key,
            inbox_entity_id,
            event or "created",
            notification_id=int(master.id),
        )

    # Exactly-once: skip users who already have this source_key (re-runs, materialize)
    if inbox_source_key and user_ids:
        already = repo.user_ids_already_having_source_key(
            db,
            tenant_id=tid,
            user_ids=user_ids,
            source_key=inbox_source_key,
        )
        if already:
            user_ids = [uid for uid in user_ids if int(uid) not in already]

    kind_key = (kind or "general").strip().lower()
    if kind_key not in ("reminder", "day", "general"):
        kind_key = "general"
    # Map lifecycle reminder/day events when kind not explicitly set
    if kind_key == "general" and (event or "").strip().lower() in ("reminder", "day"):
        kind_key = (event or "").strip().lower()

    delivered, delivered_user_ids = repo.create_user_inbox_rows(
        db,
        tenant_id=tid,
        user_ids=user_ids,
        subject=subj,
        body=msg,
        module=module_key,
        notification_id=int(master.id),
        created_by=created_by,
        source_key=inbox_source_key,
        entity_id=inbox_entity_id,
        kind=kind_key,
    )
    logger.info(
        "Notification created id=%s tenant=%s recipients=%s delivered=%s module=%s source_key=%s",
        master.id,
        tid,
        len(user_ids),
        delivered,
        module_key,
        inbox_source_key,
    )
    logger.info(
        "[push-diag] inbox fan-out notification_id=%s tenant=%s recipient_user_count=%s "
        "delivered_user_count=%s module=%s event=%s",
        master.id,
        tid,
        len(user_ids),
        len(delivered_user_ids or []),
        module_key,
        event,
    )

    # 3) FCM push — only newly delivered recipients; never fail notification creation.
    # Holiday/Exam: honor tenant schedule Push ON/OFF for lifecycle and scheduled paths.
    should_push = bool(send_push) and bool(delivered_user_ids)
    if should_push and module_key in ("holiday", "exam"):
        if not _module_schedule_push_enabled(db, tenant_id=tid, module=module_key):
            logger.info(
                "[push-diag] FCM suppressed by schedule push_enabled=false "
                "notification_id=%s module=%s tenant=%s",
                master.id,
                module_key,
                tid,
            )
            should_push = False
    if not should_push:
        logger.info(
            "[push-diag] FCM not dispatched notification_id=%s send_push=%s "
            "delivered_user_count=%s module=%s",
            master.id,
            send_push,
            len(delivered_user_ids or []),
            module_key,
        )
    if should_push:
        _dispatch_fcm_push(
            db,
            tenant_id=tid,
            user_ids=delivered_user_ids,
            subject=subj,
            body=msg,
            notification_id=int(master.id),
            module=module_key,
            source_key=inbox_source_key,
        )

    return NotificationCreateResponse(
        id=int(master.id),
        from_=master.sender,
        to=master.recipient,
        subject=master.subject,
        body=master.body,
    )


def register_device_token(
    db: Session,
    *,
    tenant_id: Optional[int],
    user_id: int,
    payload: DeviceRegisterRequest,
) -> DeviceRegisterResponse:
    """Upsert the caller's FCM device token (idempotent on fcm_token)."""
    tid = _require_tenant(tenant_id)
    token = (payload.fcm_token or "").strip()
    platform = (payload.platform or "").strip().lower()
    if not token:
        raise ValidationException("fcm_token is required")
    if platform not in VALID_PLATFORMS:
        raise ValidationException("platform must be android, ios, or web")

    row = repo.upsert_device_token(
        db,
        tenant_id=tid,
        user_id=user_id,
        fcm_token=token,
        platform=platform,
        created_by=user_id,
    )
    logger.info(
        "Device token registered id=%s user=%s tenant=%s platform=%s",
        row.id,
        user_id,
        tid,
        platform,
    )
    logger.info(
        "[push-diag] device token upserted id=%s user=%s tenant=%s platform=%s "
        "is_active=%s token_length=%s",
        row.id,
        user_id,
        tid,
        platform,
        bool(row.is_active),
        len(token),
    )
    return DeviceRegisterResponse(
        id=int(row.id),
        fcm_token=row.fcm_token,
        platform=row.platform,
        is_active=bool(row.is_active),
    )


def _dispatch_fcm_push(
    db: Session,
    *,
    tenant_id: int,
    user_ids: Sequence[int],
    subject: str,
    body: str,
    notification_id: int,
    module: str,
    source_key: Optional[str] = None,
) -> None:
    """Send FCM to active tokens for resolved recipients. Errors are logged only."""
    try:
        recipient_ids = [int(uid) for uid in user_ids if uid is not None]
        if not recipient_ids:
            logger.info(
                "[push-diag] no recipient users for FCM notification_id=%s tenant=%s",
                notification_id,
                tenant_id,
            )
            return
        token_rows = repo.list_active_tokens_for_users(
            db, tenant_id=tenant_id, user_ids=recipient_ids
        )
        users_with_tokens = sorted({int(r.user_id) for r in token_rows if r.user_id is not None})
        users_without_tokens = sorted(set(recipient_ids) - set(users_with_tokens))
        tokens = [r.fcm_token for r in token_rows if r.fcm_token]
        logger.info(
            "[push-diag] device token lookup notification_id=%s tenant=%s "
            "recipient_user_count=%s users_with_token_count=%s "
            "users_without_token_count=%s token_count=%s users_with_tokens=%s "
            "users_without_tokens=%s",
            notification_id,
            tenant_id,
            len(recipient_ids),
            len(users_with_tokens),
            len(users_without_tokens),
            len(tokens),
            users_with_tokens,
            users_without_tokens,
        )
        if not tokens:
            logger.warning(
                "[push-diag] FCM skipped for notification_id=%s: no active device tokens "
                "tenant=%s recipient_user_count=%s",
                notification_id,
                tenant_id,
                len(recipient_ids),
            )
            return

        fcm_service.log_firebase_status(reason=f"dispatch notification_id={notification_id}")
        sk = (source_key or "").strip()
        success, failure, invalid = fcm_service.send_to_tokens(
            tokens=tokens,
            title=subject[:255],
            body=body[:1000] if body else subject,
            data={
                "notification_id": str(notification_id),
                "module": module or "general",
                "type": "app_notification",
                "source_key": sk[:120] if sk else "",
                "path": "/fees/invoices" if sk.startswith("fee:") else "",
            },
        )
        logger.info(
            "[push-diag] FCM dispatch complete notification_id=%s token_count=%s "
            "success=%s failure=%s invalid=%s module=%s",
            notification_id,
            len(tokens),
            success,
            failure,
            len(invalid),
            module,
        )
        if invalid:
            deactivated = repo.deactivate_device_tokens(db, fcm_tokens=invalid)
            logger.info(
                "[push-diag] Deactivated %s invalid FCM token(s) after notification_id=%s",
                deactivated,
                notification_id,
            )
    except Exception as exc:
        logger.exception(
            "[push-diag] FCM push failed for notification_id=%s type=%s error=%s "
            "(inbox create succeeded)",
            notification_id,
            type(exc).__name__,
            str(exc),
        )


def create_notification_from_request(
    db: Session,
    *,
    tenant_id: Optional[int],
    payload: NotificationCreateRequest,
    created_by: Optional[int] = None,
) -> NotificationCreateResponse:
    """HTTP-facing wrapper: maps the fixed From/To/Subject/Body request."""
    return create_notification(
        db,
        tenant_id=tenant_id,
        from_=payload.from_,
        to=payload.to,
        subject=payload.subject,
        body=payload.body,
        created_by=created_by,
    )


def _as_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _to_response(row: UserNotification) -> NotificationResponse:
    kind = (row.kind or "general").lower()
    if kind not in ("reminder", "day", "general"):
        kind = "general"
    module = (row.module or "").lower()
    if module not in VALID_MODULES:
        module = "general"
    return NotificationResponse(
        id=str(row.id),
        module=module,  # type: ignore[arg-type]
        title=row.title,
        message=row.message,
        created_at=_as_utc_datetime(row.created_at) or datetime.now(timezone.utc),
        is_read=bool(row.is_read),
        kind=kind,  # type: ignore[arg-type]
        entity_id=row.entity_id,
        source_key=(row.source_key or None),
    )


def _is_exam_holiday(holiday: Holiday) -> bool:
    """Heuristic: treat holiday rows that look exam-related as Exam module events."""
    _, _, _, _, type_label, _ = unpack_holiday_description(holiday.description)
    text = f"{holiday.holiday_type or ''} {holiday.holiday_name or ''} {type_label or ''}".upper()
    return "EXAM" in text


def _module_schedule_push_enabled(db: Session, *, tenant_id: int, module: str) -> bool:
    """Tenant admin schedule Push toggle for holiday/exam/fee (in-app is independent)."""
    config = repo.get_or_create_schedule_config(db, tenant_id=tenant_id)
    mod = (module or "").strip().lower()
    if mod == "exam":
        return bool(config.exam_push_enabled)
    if mod == "fee":
        return bool(getattr(config, "fee_push_enabled", True))
    return bool(config.holiday_push_enabled)


def _holiday_covers_day(holiday: Holiday, day: date) -> bool:
    start = holiday.start_date
    if start is None:
        return False
    end = holiday.end_date or start
    return start <= day <= end


def _holiday_audience_scope(holiday: Holiday) -> tuple[str, list[int], list[int]]:
    aud, c_ids, d_ids, _, _, _ = unpack_holiday_description(holiday.description)
    audience = (aud or "TEACHER").strip().upper() or "TEACHER"
    return audience, list(c_ids or []), list(d_ids or [])


def _active_holidays_for_window(db: Session, *, tenant_id: int, today: date, window_end: date):
    """Holidays active between today and window_end (including multi-day ranges)."""
    return (
        db.query(Holiday)
        .filter(
            Holiday.tenant_id == tenant_id,
            Holiday.is_active == True,  # noqa: E712
            Holiday.start_date <= window_end,
            or_(Holiday.end_date.is_(None), Holiday.end_date >= today),
        )
        .all()
    )


def _clamp_days_before(value: int | None, *, default: int = 1) -> int:
    try:
        n = int(value if value is not None else default)
    except (TypeError, ValueError):
        n = default
    if n < 0:
        return 0
    if n > 30:
        return 30
    return n


def _schedule_config_to_response(row) -> NotificationScheduleConfigResponse:
    return NotificationScheduleConfigResponse(
        holiday=ScheduleModuleConfig(
            reminder_enabled=bool(row.holiday_reminder_enabled),
            reminder_days_before=_clamp_days_before(row.holiday_reminder_days_before),
            day_enabled=bool(row.holiday_day_enabled),
            push_enabled=bool(row.holiday_push_enabled),
        ),
        exam=ScheduleModuleConfig(
            reminder_enabled=bool(row.exam_reminder_enabled),
            reminder_days_before=_clamp_days_before(row.exam_reminder_days_before),
            day_enabled=bool(row.exam_day_enabled),
            push_enabled=bool(row.exam_push_enabled),
        ),
        fee=ScheduleModuleConfig(
            reminder_enabled=bool(getattr(row, "fee_reminder_enabled", True)),
            reminder_days_before=_clamp_days_before(
                getattr(row, "fee_reminder_days_before", 1)
            ),
            day_enabled=bool(getattr(row, "fee_day_enabled", True)),
            push_enabled=bool(getattr(row, "fee_push_enabled", True)),
        ),
    )


def get_schedule_config(
    db: Session,
    *,
    tenant_id: Optional[int],
) -> NotificationScheduleConfigResponse:
    tid = _require_tenant(tenant_id)
    row = repo.get_or_create_schedule_config(db, tenant_id=tid)
    return _schedule_config_to_response(row)


def update_schedule_config(
    db: Session,
    *,
    tenant_id: Optional[int],
    payload: NotificationScheduleConfigUpdateRequest,
    updated_by: Optional[int] = None,
) -> NotificationScheduleConfigResponse:
    tid = _require_tenant(tenant_id)
    if payload.holiday is None and payload.exam is None and payload.fee is None:
        raise ValidationException("At least one of holiday, exam, or fee config is required")

    row = repo.get_or_create_schedule_config(db, tenant_id=tid, created_by=updated_by)
    kwargs: dict = {"updated_by": updated_by}
    if payload.holiday is not None:
        kwargs.update(
            holiday_reminder_enabled=payload.holiday.reminder_enabled,
            holiday_reminder_days_before=_clamp_days_before(
                payload.holiday.reminder_days_before
            ),
            holiday_day_enabled=payload.holiday.day_enabled,
            holiday_push_enabled=payload.holiday.push_enabled,
        )
    if payload.exam is not None:
        kwargs.update(
            exam_reminder_enabled=payload.exam.reminder_enabled,
            exam_reminder_days_before=_clamp_days_before(payload.exam.reminder_days_before),
            exam_day_enabled=payload.exam.day_enabled,
            exam_push_enabled=payload.exam.push_enabled,
        )
    if payload.fee is not None:
        kwargs.update(
            fee_reminder_enabled=payload.fee.reminder_enabled,
            fee_reminder_days_before=_clamp_days_before(payload.fee.reminder_days_before),
            fee_day_enabled=payload.fee.day_enabled,
            fee_push_enabled=payload.fee.push_enabled,
        )
    updated = repo.update_schedule_config(db, row=row, **kwargs)
    return _schedule_config_to_response(updated)


def _build_holiday_exam_copy(
    *,
    module: str,
    name: str,
    event: str,
    event_day: date,
    days_before: int,
) -> tuple[str, str]:
    """Title/body for holiday.reminder|day and exam.reminder|day."""
    if event == "day":
        if module == "exam":
            title = f"{name} — today"
            message = (
                f"Exam day: {name} is scheduled today. "
                "Please ensure students arrive on time with required materials."
            )
        else:
            title = f"{name} — today"
            message = (
                f"Holiday today: {name}. Classes and regular activities are suspended "
                "as per the academic calendar."
            )
        return title, message

    # reminder
    if days_before == 1:
        when = "tomorrow"
    else:
        when = f"in {days_before} day{'s' if days_before != 1 else ''}"
    on_date = event_day.isoformat()
    if module == "exam":
        title = f"Reminder: {name} {when}"
        message = (
            f"{name} is scheduled for {on_date} ({when}). "
            "Confirm exam seating and circulate last-minute instructions if needed."
        )
    else:
        title = f"Reminder: {name} {when}"
        message = (
            f"{name} is scheduled for {on_date} ({when}). "
            "Plan activities and communications accordingly."
        )
    return title, message


def _emit_scheduled_holiday_exam_event(
    db: Session,
    *,
    tenant_id: int,
    holiday: Holiday,
    module: str,
    event: str,
    event_day: date,
    days_before: int,
    send_push: bool,
) -> int:
    """
    Create one holiday/exam reminder or day notification via the shared create API.

    Returns number of newly created inbox rows (0 on skip/error).
    """
    is_exam = module == "exam"
    name = (holiday.holiday_name or "Event").strip() or "Event"
    title, message = _build_holiday_exam_copy(
        module=module,
        name=name,
        event=event,
        event_day=event_day,
        days_before=days_before,
    )
    source_key = entity_source_key(module, int(holiday.id), event, day=event_day)
    audience, class_ids, division_ids = _holiday_audience_scope(holiday)

    try:
        before_ids = repo.resolve_holiday_recipient_user_ids(
            db,
            tenant_id=tenant_id,
            audience=audience,
            class_ids=class_ids,
            division_ids=division_ids,
        )
        before_ids = [
            uid
            for uid in before_ids
            if not _holiday_authored_by_user(
                db, tenant_id=tenant_id, user_id=int(uid), holiday=holiday
            )
        ]
        if not before_ids:
            return 0

        existing_before = repo.user_ids_already_having_source_key(
            db,
            tenant_id=tenant_id,
            user_ids=before_ids,
            source_key=source_key,
        )
        eligible = [u for u in before_ids if int(u) not in existing_before]
        if not eligible:
            return 0

        eligible = repo.filter_user_ids_by_module_setting(
            db, tenant_id=tenant_id, user_ids=eligible, module=module
        )
        if not eligible:
            return 0

        create_notification(
            db,
            tenant_id=tenant_id,
            from_="System",
            to=audience,
            subject=title,
            body=message,
            created_by=None,
            module=module,
            entity_id=int(holiday.id),
            source_key=source_key,
            event=event,
            kind=event,
            send_push=send_push,
            recipient_user_ids=eligible,
            filter_user_module_settings=False,
            holiday_class_ids=class_ids,
            holiday_division_ids=division_ids,
        )
        existing_after = repo.user_ids_already_having_source_key(
            db,
            tenant_id=tenant_id,
            user_ids=eligible,
            source_key=source_key,
        )
        created = len(
            [u for u in eligible if int(u) in existing_after and int(u) not in existing_before]
        )
        return max(created, 0)
    except Exception:
        logger.exception(
            "Scheduled %s.%s failed tenant=%s holiday_id=%s day=%s",
            module,
            event,
            tenant_id,
            holiday.id,
            event_day,
        )
        return 0


def process_scheduled_holiday_exam_notifications(
    db: Session,
    *,
    as_of: Optional[date] = None,
    tenant_ids: Optional[Sequence[int]] = None,
) -> NotificationScheduleProcessResponse:
    """
    Process due holiday/exam reminder and day events for active tenants.

    Uses create_notification + entity_source_key for exactly-once in-app + FCM.
    Safe to re-run; duplicates are blocked by UQ(tenant, user, source_key).
    """
    today = as_of or date.today()
    ids = list(tenant_ids) if tenant_ids is not None else repo.list_active_tenant_ids(db)
    tenants_processed = 0
    events_processed = 0
    notifications_created = 0

    for tenant_id in ids:
        tid = int(tenant_id)
        try:
            config = repo.get_or_create_schedule_config(db, tenant_id=tid)
        except Exception:
            logger.exception("Failed to load schedule config for tenant=%s", tid)
            continue

        holiday_days = _clamp_days_before(config.holiday_reminder_days_before)
        exam_days = _clamp_days_before(config.exam_reminder_days_before)
        window_end = today + timedelta(days=max(holiday_days, exam_days, 1))
        holidays = _active_holidays_for_window(
            db, tenant_id=tid, today=today, window_end=window_end
        )
        tenants_processed += 1

        for h in holidays:
            is_exam = _is_exam_holiday(h)
            module = "exam" if is_exam else "holiday"
            reminder_enabled = (
                bool(config.exam_reminder_enabled)
                if is_exam
                else bool(config.holiday_reminder_enabled)
            )
            day_enabled = (
                bool(config.exam_day_enabled) if is_exam else bool(config.holiday_day_enabled)
            )
            push_enabled = (
                bool(config.exam_push_enabled)
                if is_exam
                else bool(config.holiday_push_enabled)
            )
            days_before = exam_days if is_exam else holiday_days

            if day_enabled and _holiday_covers_day(h, today):
                events_processed += 1
                notifications_created += _emit_scheduled_holiday_exam_event(
                    db,
                    tenant_id=tid,
                    holiday=h,
                    module=module,
                    event="day",
                    event_day=today,
                    days_before=0,
                    send_push=push_enabled,
                )

            if reminder_enabled and days_before >= 0:
                target = today + timedelta(days=days_before)
                if _holiday_covers_day(h, target):
                    events_processed += 1
                    notifications_created += _emit_scheduled_holiday_exam_event(
                        db,
                        tenant_id=tid,
                        holiday=h,
                        module=module,
                        event="reminder",
                        event_day=target,
                        days_before=days_before,
                        send_push=push_enabled,
                    )

    logger.info(
        "Scheduled holiday/exam process as_of=%s tenants=%s events=%s created=%s",
        today.isoformat(),
        tenants_processed,
        events_processed,
        notifications_created,
    )
    return NotificationScheduleProcessResponse(
        tenants_processed=tenants_processed,
        events_processed=events_processed,
        notifications_created=notifications_created,
        message="Scheduled notifications processed",
    )


def _build_fee_due_copy(
    *,
    student_name: str,
    installment: str,
    due_amount: float,
    due_date: date,
    event: str,
    days_before: int,
    as_of: date | None = None,
) -> tuple[str, str]:
    """Title/body for fee.reminder and fee.day (including overdue)."""
    amount_text = f"₹{due_amount:,.2f}"
    installment_label = (installment or "installment").strip() or "installment"
    name = (student_name or "Student").strip() or "Student"
    on_date = due_date.isoformat()
    today = as_of or date.today()

    if event == "day":
        if due_date < today:
            title = f"Fee overdue — {name}"
            message = (
                f"Fee of {amount_text} for {installment_label} was due on {on_date} "
                "and is still outstanding. Please complete the payment."
            )
        else:
            title = f"Fee due today — {name}"
            message = (
                f"Fee of {amount_text} for {installment_label} is due today ({on_date}). "
                "Please complete the payment to avoid overdue status."
            )
        return title, message

    if days_before == 1:
        when = "tomorrow"
    else:
        when = f"in {days_before} day{'s' if days_before != 1 else ''}"
    title = f"Fee reminder — {name}"
    message = (
        f"Fee of {amount_text} for {installment_label} is due on {on_date} ({when}). "
        "Please arrange payment before the due date."
    )
    return title, message


def _fee_source_key(*, installment_id: int, event: str, event_day: date) -> str:
    """Stable fee schedule source_key (module stays general for inbox settings)."""
    ev = (event or "reminder").strip().lower()
    if ev not in ("day", "reminder"):
        ev = "reminder"
    return f"fee:{int(installment_id)}:{ev}:{event_day.isoformat()}"


def _resolve_fee_reminder_recipient_user_ids(
    db: Session,
    *,
    tenant_id: int,
    student,
) -> list[int]:
    """Student login + linked parent login (by LeadParent email/phone)."""
    from app.models.lead import LeadParent
    from app.models.user import User
    from app.services.homework_access import resolve_user_id_for_student
    from sqlalchemy import or_

    recipient_ids: set[int] = set()
    student_user_id = resolve_user_id_for_student(db, student)
    if student_user_id is not None:
        recipient_ids.add(int(student_user_id))

    parent_id = getattr(student, "parent_id", None)
    if parent_id:
        parent = (
            db.query(LeadParent)
            .filter(
                LeadParent.id == int(parent_id),
                LeadParent.tenant_id == tenant_id,
                LeadParent.is_deleted == False,  # noqa: E712
            )
            .first()
        )
        if parent is not None:
            identity_filters = []
            if parent.email:
                identity_filters.append(User.email.ilike(str(parent.email).strip()))
            if parent.mobile_number:
                identity_filters.append(User.phone_number == str(parent.mobile_number).strip())
            if identity_filters:
                parent_users = (
                    db.query(User)
                    .filter(
                        User.tenant_id == tenant_id,
                        User.is_deleted == False,  # noqa: E712
                        User.is_active == True,  # noqa: E712
                        or_(*identity_filters),
                    )
                    .all()
                )
                for u in parent_users:
                    recipient_ids.add(int(u.id))

    return sorted(recipient_ids)


def _emit_scheduled_fee_due_event(
    db: Session,
    *,
    tenant_id: int,
    row: dict,
    event: str,
    event_day: date,
    days_before: int,
    send_push: bool,
) -> int:
    """
    Create fee due reminder/day notification for student (+ parent) login users.

    Returns number of newly created inbox rows (0 on skip/error).
    """
    from app.models.student import Student

    student_id = int(row["student_id"])
    installment_id = int(row["student_installment_id"])
    actual_due = row.get("due_date") or event_day
    title, message = _build_fee_due_copy(
        student_name=str(row.get("student_name") or ""),
        installment=str(row.get("installment") or ""),
        due_amount=float(row.get("due_amount") or 0),
        due_date=actual_due,
        event=event,
        days_before=days_before,
        as_of=event_day,
    )
    source_key = _fee_source_key(
        installment_id=installment_id, event=event, event_day=event_day
    )

    try:
        student = (
            db.query(Student)
            .filter(
                Student.id == student_id,
                Student.tenant_id == tenant_id,
            )
            .first()
        )
        if student is None:
            return 0

        eligible = _resolve_fee_reminder_recipient_user_ids(
            db, tenant_id=tenant_id, student=student
        )
        if not eligible:
            logger.info(
                "Fee %s skipped — no student/parent login tenant=%s student_id=%s",
                event,
                tenant_id,
                student_id,
            )
            return 0

        existing_before = repo.user_ids_already_having_source_key(
            db,
            tenant_id=tenant_id,
            user_ids=eligible,
            source_key=source_key,
        )
        eligible = [u for u in eligible if int(u) not in existing_before]
        if not eligible:
            return 0

        create_notification(
            db,
            tenant_id=tenant_id,
            from_="System",
            to=",".join(str(uid) for uid in eligible),
            subject=title,
            body=message,
            created_by=None,
            module="general",
            entity_id=installment_id,
            source_key=source_key,
            event=event,
            kind=event,
            send_push=send_push,
            recipient_user_ids=eligible,
            filter_user_module_settings=False,
        )
        existing_after = repo.user_ids_already_having_source_key(
            db,
            tenant_id=tenant_id,
            user_ids=eligible,
            source_key=source_key,
        )
        created = len([u for u in eligible if int(u) in existing_after])
        return max(created, 0)
    except Exception:
        logger.exception(
            "Scheduled fee.%s failed tenant=%s student_id=%s installment_id=%s day=%s",
            event,
            tenant_id,
            student_id,
            installment_id,
            event_day,
        )
        return 0


def process_scheduled_fee_notifications(
    db: Session,
    *,
    as_of: Optional[date] = None,
    tenant_ids: Optional[Sequence[int]] = None,
) -> NotificationScheduleProcessResponse:
    """
    Process due fee reminder and day events for active tenants.

    Day: outstanding with due_date <= today (due today + overdue), once per day.
    Reminder: outstanding with due_date == today + days_before.
    """
    from app.services import fee_service
    from app.services.homework_service import resolve_current_academic_year_id

    today = as_of or date.today()
    ids = list(tenant_ids) if tenant_ids is not None else repo.list_active_tenant_ids(db)
    tenants_processed = 0
    events_processed = 0
    notifications_created = 0

    for tenant_id in ids:
        tid = int(tenant_id)
        try:
            config = repo.get_or_create_schedule_config(db, tenant_id=tid)
        except Exception:
            logger.exception("Failed to load schedule config for tenant=%s", tid)
            continue

        reminder_enabled = bool(getattr(config, "fee_reminder_enabled", True))
        day_enabled = bool(getattr(config, "fee_day_enabled", True))
        push_enabled = bool(getattr(config, "fee_push_enabled", True))
        days_before = _clamp_days_before(getattr(config, "fee_reminder_days_before", 1))

        if not reminder_enabled and not day_enabled:
            tenants_processed += 1
            continue

        academic_year_id = resolve_current_academic_year_id(db, tid)
        if academic_year_id is None:
            logger.warning("Skipping fee schedule for tenant=%s — no academic year", tid)
            tenants_processed += 1
            continue

        tenants_processed += 1

        if day_enabled:
            try:
                dues = fee_service.list_fee_dues_for_due_date(
                    db,
                    tenant_id=tid,
                    academic_year_id=int(academic_year_id),
                    due_on_or_before=today,
                )
            except Exception:
                logger.exception("Failed to list fee day dues tenant=%s", tid)
                dues = []
            for row in dues:
                events_processed += 1
                notifications_created += _emit_scheduled_fee_due_event(
                    db,
                    tenant_id=tid,
                    row=row,
                    event="day",
                    event_day=today,
                    days_before=0,
                    send_push=push_enabled,
                )

        if reminder_enabled:
            target = today + timedelta(days=days_before)
            # Avoid double-sending when days_before=0 (same day as day event)
            if not (day_enabled and target == today):
                try:
                    dues = fee_service.list_fee_dues_for_due_date(
                        db,
                        tenant_id=tid,
                        academic_year_id=int(academic_year_id),
                        due_date=target,
                    )
                except Exception:
                    logger.exception(
                        "Failed to list fee reminder dues tenant=%s day=%s", tid, target
                    )
                    dues = []
                for row in dues:
                    events_processed += 1
                    notifications_created += _emit_scheduled_fee_due_event(
                        db,
                        tenant_id=tid,
                        row=row,
                        event="reminder",
                        event_day=target,
                        days_before=days_before,
                        send_push=push_enabled,
                    )

    logger.info(
        "Scheduled fee process as_of=%s tenants=%s events=%s created=%s",
        today.isoformat(),
        tenants_processed,
        events_processed,
        notifications_created,
    )
    return NotificationScheduleProcessResponse(
        tenants_processed=tenants_processed,
        events_processed=events_processed,
        notifications_created=notifications_created,
        message="Scheduled fee notifications processed",
    )


def process_scheduled_notifications(
    db: Session,
    *,
    as_of: Optional[date] = None,
    tenant_ids: Optional[Sequence[int]] = None,
) -> NotificationScheduleProcessResponse:
    """Run holiday/exam and fee scheduled processors; aggregate counts."""
    holiday = process_scheduled_holiday_exam_notifications(
        db, as_of=as_of, tenant_ids=tenant_ids
    )
    fee = process_scheduled_fee_notifications(db, as_of=as_of, tenant_ids=tenant_ids)
    return NotificationScheduleProcessResponse(
        tenants_processed=max(holiday.tenants_processed, fee.tenants_processed),
        events_processed=holiday.events_processed + fee.events_processed,
        notifications_created=holiday.notifications_created + fee.notifications_created,
        message="Scheduled notifications processed",
    )


def _students_for_fee_materialize(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    email: str,
    viewer_context: HomeworkViewerContext | None,
) -> list:
    """Students linked to the inbox viewer (student self or parent children)."""
    from app.models.student import Student
    from app.services.homework_access import (
        _resolve_parent_students,
        _resolve_student_record,
    )

    if viewer_context is None:
        return []
    if viewer_context.kind == "student":
        student = _resolve_student_record(
            db, tenant_id=tenant_id, user_id=user_id, email=email or ""
        )
        return [student] if student is not None else []
    if viewer_context.kind == "parent":
        return _resolve_parent_students(
            db, tenant_id=tenant_id, user_id=user_id, email=email or ""
        )
    return []


def _materialize_fee_due_events(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    today: date,
    viewer_context: HomeworkViewerContext | None = None,
    email: str = "",
) -> None:
    """
    Lazy inbox materialization for fee due/reminder (student/parent viewers).

    Does not send FCM — scheduler handles push. source_key prevents duplicates.
    """
    if viewer_context is None or viewer_context.kind not in ("student", "parent"):
        return

    from app.services import fee_service
    from app.services.homework_service import resolve_current_academic_year_id

    config = repo.get_or_create_schedule_config(db, tenant_id=tenant_id)
    reminder_enabled = bool(getattr(config, "fee_reminder_enabled", True))
    day_enabled = bool(getattr(config, "fee_day_enabled", True))
    if not reminder_enabled and not day_enabled:
        return

    students = _students_for_fee_materialize(
        db,
        tenant_id=tenant_id,
        user_id=user_id,
        email=email,
        viewer_context=viewer_context,
    )
    if not students:
        return

    academic_year_id = resolve_current_academic_year_id(db, tenant_id)
    if academic_year_id is None:
        return

    student_ids = [int(s.id) for s in students if getattr(s, "id", None) is not None]
    if not student_ids:
        return

    days_before = _clamp_days_before(getattr(config, "fee_reminder_days_before", 1))
    candidates: List[UserNotification] = []
    source_keys: List[str] = []

    if day_enabled:
        dues = fee_service.list_fee_dues_for_due_date(
            db,
            tenant_id=tenant_id,
            academic_year_id=int(academic_year_id),
            due_on_or_before=today,
            student_ids=student_ids,
        )
        for row in dues:
            installment_id = int(row["student_installment_id"])
            key = _fee_source_key(
                installment_id=installment_id, event="day", event_day=today
            )
            source_keys.append(key)
            title, message = _build_fee_due_copy(
                student_name=str(row.get("student_name") or ""),
                installment=str(row.get("installment") or ""),
                due_amount=float(row.get("due_amount") or 0),
                due_date=row.get("due_date") or today,
                event="day",
                days_before=0,
                as_of=today,
            )
            candidates.append(
                UserNotification(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    module="general",
                    title=title,
                    message=message,
                    kind="day",
                    is_read=False,
                    source_key=key,
                    entity_id=installment_id,
                    created_at=datetime.utcnow(),
                    created_by=None,
                )
            )

    if reminder_enabled:
        target = today + timedelta(days=days_before)
        if not (day_enabled and target == today):
            dues = fee_service.list_fee_dues_for_due_date(
                db,
                tenant_id=tenant_id,
                academic_year_id=int(academic_year_id),
                due_date=target,
                student_ids=student_ids,
            )
            for row in dues:
                installment_id = int(row["student_installment_id"])
                key = _fee_source_key(
                    installment_id=installment_id, event="reminder", event_day=target
                )
                source_keys.append(key)
                title, message = _build_fee_due_copy(
                    student_name=str(row.get("student_name") or ""),
                    installment=str(row.get("installment") or ""),
                    due_amount=float(row.get("due_amount") or 0),
                    due_date=row.get("due_date") or target,
                    event="reminder",
                    days_before=days_before,
                    as_of=today,
                )
                candidates.append(
                    UserNotification(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        module="general",
                        title=title,
                        message=message,
                        kind="reminder",
                        is_read=False,
                        source_key=key,
                        entity_id=installment_id,
                        created_at=datetime.utcnow(),
                        created_by=None,
                    )
                )

    if not candidates:
        return

    existing = repo.existing_source_keys(
        db, tenant_id=tenant_id, user_id=user_id, source_keys=source_keys
    )
    to_create = [c for c in candidates if c.source_key not in existing]
    if to_create:
        created, _ = repo.bulk_insert_notifications(db, rows=to_create)
        logger.info(
            "Materialized %s fee due notification(s) for user %s tenant %s",
            created,
            user_id,
            tenant_id,
        )


def _materialize_holiday_exam_events(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    today: date,
) -> None:
    """
    Lazy inbox materialization safety net for holiday/exam day + reminder.

    Uses tenant admin schedule config (days before / enabled). Does not send FCM —
    the background scheduler handles push. source_key guarantees no duplicates.
    """
    config = repo.get_or_create_schedule_config(db, tenant_id=tenant_id)
    holiday_days = _clamp_days_before(config.holiday_reminder_days_before)
    exam_days = _clamp_days_before(config.exam_reminder_days_before)
    window_end = today + timedelta(days=max(holiday_days, exam_days, 1))
    holidays = _active_holidays_for_window(
        db, tenant_id=tenant_id, today=today, window_end=window_end
    )

    candidates: List[UserNotification] = []
    source_keys: List[str] = []

    for h in holidays:
        if _holiday_authored_by_user(db, tenant_id=tenant_id, user_id=user_id, holiday=h):
            continue
        is_exam = _is_exam_holiday(h)
        module = "exam" if is_exam else "holiday"
        # Respect user module settings
        settings_row = repo.get_settings(db, tenant_id=tenant_id, user_id=user_id)
        if settings_row is not None:
            if is_exam and not settings_row.exam_enabled:
                continue
            if not is_exam and not settings_row.holiday_enabled:
                continue
        # Admin event enabled
        day_enabled = (
            bool(config.exam_day_enabled) if is_exam else bool(config.holiday_day_enabled)
        )
        reminder_enabled = (
            bool(config.exam_reminder_enabled)
            if is_exam
            else bool(config.holiday_reminder_enabled)
        )
        days_before = exam_days if is_exam else holiday_days
        name = (h.holiday_name or "Event").strip() or "Event"

        if day_enabled and _holiday_covers_day(h, today):
            key = entity_source_key(module, int(h.id), "day", day=today)
            source_keys.append(key)
            title, message = _build_holiday_exam_copy(
                module=module,
                name=name,
                event="day",
                event_day=today,
                days_before=0,
            )
            candidates.append(
                UserNotification(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    module=module,
                    title=title,
                    message=message,
                    kind="day",
                    is_read=False,
                    source_key=key,
                    entity_id=h.id,
                    created_at=datetime.utcnow(),
                    created_by=user_id,
                )
            )

        if reminder_enabled and days_before >= 0:
            target = today + timedelta(days=days_before)
            if _holiday_covers_day(h, target):
                key = entity_source_key(module, int(h.id), "reminder", day=target)
                source_keys.append(key)
                title, message = _build_holiday_exam_copy(
                    module=module,
                    name=name,
                    event="reminder",
                    event_day=target,
                    days_before=days_before,
                )
                candidates.append(
                    UserNotification(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        module=module,
                        title=title,
                        message=message,
                        kind="reminder",
                        is_read=False,
                        source_key=key,
                        entity_id=h.id,
                        created_at=datetime.utcnow(),
                        created_by=user_id,
                    )
                )

    if not candidates:
        return

    existing = repo.existing_source_keys(
        db, tenant_id=tenant_id, user_id=user_id, source_keys=source_keys
    )
    to_create = [c for c in candidates if c.source_key not in existing]
    if to_create:
        created, _ = repo.bulk_insert_notifications(db, rows=to_create)
        logger.info(
            "Materialized %s holiday/exam notification(s) for user %s tenant %s",
            created,
            user_id,
            tenant_id,
        )


def _materialize_notice_events(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    today: date,
    viewer_context: HomeworkViewerContext | None = None,
) -> None:
    since = datetime.combine(today - timedelta(days=_MATERIALIZE_LOOKBACK_DAYS), datetime.min.time())
    notices = (
        db.query(Notice)
        .filter(
            Notice.tenant_id == tenant_id,
            Notice.is_deleted == False,  # noqa: E712
            Notice.is_published == True,  # noqa: E712
            Notice.created_at >= since,
        )
        .order_by(Notice.created_at.desc())
        .limit(_MAX_SOURCE_ITEMS)
        .all()
    )
    if not notices:
        return

    # created key (module:id) + published key so eager create/publish and materialize share keys
    source_keys: List[str] = []
    visible_notices: List[Notice] = []
    for n in notices:
        if int(n.created_by or 0) == int(user_id):
            continue
        if not _notice_visible_to_viewer(
            db,
            tenant_id=tenant_id,
            notice_id=int(n.id),
            viewer_context=viewer_context,
        ):
            continue
        visible_notices.append(n)
        source_keys.append(entity_source_key("notice", int(n.id), "created"))
        source_keys.append(entity_source_key("notice", int(n.id), "published"))
    if not visible_notices:
        return

    existing = repo.existing_source_keys(
        db, tenant_id=tenant_id, user_id=user_id, source_keys=source_keys
    )
    candidates: List[UserNotification] = []
    for n in visible_notices:
        created_key = entity_source_key("notice", int(n.id), "created")
        published_key = entity_source_key("notice", int(n.id), "published")
        # Skip if any lifecycle key already delivered via eager create/publish
        if created_key in existing or published_key in existing:
            continue
        title = (n.title or "New notice").strip() or "New notice"
        desc = (n.description or "").strip()
        message = desc[:500] if desc else f"A notice has been posted: {title}"
        candidates.append(
            UserNotification(
                tenant_id=tenant_id,
                user_id=user_id,
                module="notice",
                title=title,
                message=message,
                kind="general",
                is_read=False,
                source_key=created_key,
                entity_id=n.id,
                created_at=n.published_at or n.created_at or datetime.utcnow(),
                created_by=user_id,
            )
        )
    if candidates:
        created, _ = repo.bulk_insert_notifications(db, rows=candidates)
        logger.info(
            "Materialized %s notice notification(s) for user %s tenant %s",
            created,
            user_id,
            tenant_id,
        )


def _materialize_syllabus_events(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    today: date,
    viewer_context: HomeworkViewerContext | None = None,
) -> None:
    since = datetime.combine(today - timedelta(days=_MATERIALIZE_LOOKBACK_DAYS), datetime.min.time())
    query = (
        db.query(Syllabus)
        .filter(
            Syllabus.tenant_id == tenant_id,
            Syllabus.is_deleted == False,  # noqa: E712
            Syllabus.created_at >= since,
        )
        .order_by(Syllabus.created_at.desc())
    )
    scoped_class_ids = _scoped_class_ids(viewer_context)
    if scoped_class_ids is not None:
        if not scoped_class_ids:
            if not (viewer_context and viewer_context.kind == "teacher"):
                return
        else:
            query = query.filter(Syllabus.class_id.in_(sorted(scoped_class_ids)))
    rows = query.limit(_MAX_SOURCE_ITEMS).all()
    if not rows:
        return

    source_keys = [entity_source_key("syllabus", int(s.id), "created") for s in rows]
    existing = repo.existing_source_keys(
        db, tenant_id=tenant_id, user_id=user_id, source_keys=source_keys
    )
    candidates: List[UserNotification] = []
    for s in rows:
        if int(s.created_by or 0) == int(user_id):
            continue
        key = entity_source_key("syllabus", int(s.id), "created")
        if key in existing:
            continue
        month = (s.month or "").strip()
        class_label = ""
        try:
            if s.class_model and getattr(s.class_model, "name", None):
                class_label = str(s.class_model.name)
        except Exception:
            class_label = ""
        title = "New syllabus published"
        if class_label and month:
            message = f"Syllabus for {class_label} ({month}) has been published and is ready for review."
        elif class_label:
            message = f"Syllabus for {class_label} has been published and is ready for review."
        else:
            message = "A syllabus has been published and is ready for review."
        candidates.append(
            UserNotification(
                tenant_id=tenant_id,
                user_id=user_id,
                module="syllabus",
                title=title,
                message=message,
                kind="general",
                is_read=False,
                source_key=key,
                entity_id=s.id,
                created_at=s.created_at or datetime.utcnow(),
                created_by=user_id,
            )
        )
    if candidates:
        created, _ = repo.bulk_insert_notifications(db, rows=candidates)
        logger.info(
            "Materialized %s syllabus notification(s) for user %s tenant %s",
            created,
            user_id,
            tenant_id,
        )


def materialize_notifications(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    viewer_context: HomeworkViewerContext | None = None,
    email: str = "",
) -> None:
    """
    Idempotently create inbox rows from real module data, scoped to the viewer's class.
    Holiday/Exam/Fee: day + configurable reminder. Notice/Syllabus: recent published/created rows.
    """
    today = date.today()
    try:
        _materialize_holiday_exam_events(db, tenant_id=tenant_id, user_id=user_id, today=today)
    except Exception:
        logger.exception(
            "Holiday/exam notification materialization failed for tenant=%s user=%s",
            tenant_id,
            user_id,
        )
    try:
        _materialize_fee_due_events(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            today=today,
            viewer_context=viewer_context,
            email=email,
        )
    except Exception:
        logger.exception(
            "Fee due notification materialization failed for tenant=%s user=%s",
            tenant_id,
            user_id,
        )
    try:
        _materialize_notice_events(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            today=today,
            viewer_context=viewer_context,
        )
    except Exception:
        logger.exception(
            "Notice notification materialization failed for tenant=%s user=%s",
            tenant_id,
            user_id,
        )
    try:
        _materialize_syllabus_events(
            db,
            tenant_id=tenant_id,
            user_id=user_id,
            today=today,
            viewer_context=viewer_context,
        )
    except Exception:
        logger.exception(
            "Syllabus notification materialization failed for tenant=%s user=%s",
            tenant_id,
            user_id,
        )


def get_settings(
    db: Session,
    *,
    tenant_id: Optional[int],
    user_id: int,
) -> NotificationSettingsResponse:
    tid = _require_tenant(tenant_id)
    row = repo.get_or_create_settings(db, tenant_id=tid, user_id=user_id)
    return _settings_to_response(row)


def update_settings(
    db: Session,
    *,
    tenant_id: Optional[int],
    user_id: int,
    payload: NotificationSettingsUpdateRequest,
) -> NotificationSettingsResponse:
    tid = _require_tenant(tenant_id)
    if (
        payload.syllabus is None
        and payload.holiday is None
        and payload.notice is None
        and payload.exam is None
    ):
        raise ValidationException("At least one module setting is required")

    row = repo.get_or_create_settings(db, tenant_id=tid, user_id=user_id)
    updated = repo.update_settings(
        db,
        row=row,
        syllabus=payload.syllabus,
        holiday=payload.holiday,
        notice=payload.notice,
        exam=payload.exam,
        user_id=user_id,
    )
    return _settings_to_response(updated)


def _fee_due_schedule_flags(db: Session, tenant_id: int) -> tuple[bool, bool]:
    """(reminder_enabled, day_enabled). Missing config keeps the default of on."""
    row = repo.get_schedule_config(db, tenant_id=tenant_id)
    if row is None:
        return True, True
    return (
        bool(getattr(row, "fee_reminder_enabled", True)),
        bool(getattr(row, "fee_day_enabled", True)),
    )


def list_notifications(
    db: Session,
    *,
    tenant_id: Optional[int],
    user_id: int,
    page: int = 0,
    size: int = 50,
    email: str = "",
    legacy_role: object = None,
) -> NotificationListResponse:
    tid = _require_tenant(tenant_id)
    settings_row = repo.get_or_create_settings(db, tenant_id=tid, user_id=user_id)
    viewer_context = _resolve_viewer_context(
        db,
        tenant_id=tid,
        user_id=user_id,
        email=email,
        legacy_role=legacy_role,
    )
    materialize_notifications(
        db,
        tenant_id=tid,
        user_id=user_id,
        viewer_context=viewer_context,
        email=email,
    )
    enabled = _enabled_modules_from_settings(settings_row)
    fee_reminder_enabled, fee_day_enabled = _fee_due_schedule_flags(db, tid)
    rows, total = repo.list_notifications(
        db,
        tenant_id=tid,
        user_id=user_id,
        enabled_modules=enabled,
        page=page,
        size=size,
        viewer_context=viewer_context,
        fee_reminder_enabled=fee_reminder_enabled,
        fee_day_enabled=fee_day_enabled,
    )
    return NotificationListResponse(
        items=[_to_response(r) for r in rows],
        total=total,
        page=page,
        size=size,
    )


def get_unread_count(
    db: Session,
    *,
    tenant_id: Optional[int],
    user_id: int,
    email: str = "",
    legacy_role: object = None,
) -> NotificationCountResponse:
    tid = _require_tenant(tenant_id)
    settings_row = repo.get_or_create_settings(db, tenant_id=tid, user_id=user_id)
    viewer_context = _resolve_viewer_context(
        db,
        tenant_id=tid,
        user_id=user_id,
        email=email,
        legacy_role=legacy_role,
    )
    materialize_notifications(
        db,
        tenant_id=tid,
        user_id=user_id,
        viewer_context=viewer_context,
        email=email,
    )
    enabled = _enabled_modules_from_settings(settings_row)
    fee_reminder_enabled, fee_day_enabled = _fee_due_schedule_flags(db, tid)
    count = repo.count_unread(
        db,
        tenant_id=tid,
        user_id=user_id,
        enabled_modules=enabled,
        viewer_context=viewer_context,
        fee_reminder_enabled=fee_reminder_enabled,
        fee_day_enabled=fee_day_enabled,
    )
    return NotificationCountResponse(count=count)


def mark_as_read(
    db: Session,
    *,
    tenant_id: Optional[int],
    user_id: int,
    notification_id: int,
) -> NotificationMarkReadResponse:
    tid = _require_tenant(tenant_id)
    row = repo.get_notification(
        db,
        tenant_id=tid,
        user_id=user_id,
        notification_id=notification_id,
    )
    if not row:
        raise NotFoundException("Notification", notification_id)
    _, already = repo.mark_as_read(db, row=row)
    return NotificationMarkReadResponse(
        message="Notification marked as read" if not already else "Notification already read",
        notification_id=str(notification_id),
        already_read=already,
    )


def mark_module_as_read(
    db: Session,
    *,
    tenant_id: Optional[int],
    user_id: int,
    module: str,
) -> NotificationModuleMarkReadResponse:
    """Mark every unread inbox notification for one module (e.g. all holiday alerts)."""
    tid = _require_tenant(tenant_id)
    module_key = (module or "").strip().lower()
    if module_key not in VALID_MODULES:
        raise ValidationException(f"Invalid notification module: {module}")

    marked = repo.mark_module_as_read(
        db,
        tenant_id=tid,
        user_id=user_id,
        module=module_key,
    )
    return NotificationModuleMarkReadResponse(
        message=(
            f"Marked {marked} notification(s) as read"
            if marked
            else "No unread notifications for this module"
        ),
        module=module_key,  # type: ignore[arg-type]
        marked_count=marked,
    )
