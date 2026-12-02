import axiosInstance from "../client";

export interface AttendanceOverview {
  present: number;
  absent: number;
  half_day: number;
  leave: number;
  present_boys?: number;
  present_girls?: number;
  absent_boys?: number;
  absent_girls?: number;
}

export interface LeadStatusCount {
  status: string;
  color_code: string | null;
  count: number;
}

export interface FeeCollectionSummary {
  total_fee: number;
  total_paid: number;
  total_balance: number;
}

export interface DashboardFeeDueItem {
  student_id: number;
  student_name: string;
  class_name: string | null;
  installment: string | null;
  invoice_row_id: number | null;
  due_amount: number;
  due_date: string | null;
}

export interface AdminFeeOverview {
  academic_year_id: number | null;
  total_fee: number;
  total_collected: number;
  total_pending: number;
  collection_percentage: number;
  paid_invoices: number;
  partial_invoices: number;
  pending_invoices: number;
  students_with_dues: number;
  today_collected: number;
  month_collected: number;
  pending_approval_count: number;
  pending_approval_amount: number;
  due_total: number;
  due_count: number;
  /** null = Due Fee list shows every outstanding installment (no look-ahead window). */
  due_window_days: number | null;
  upcoming_dues: DashboardFeeDueItem[];
}

export interface ClassStudentCount {
  class_name: string;
  count: number;
}

export interface StudentSnapshot {
  active_students: number;
  total_classes: number;
  boys_count: number;
  girls_count: number;
  class_breakdown: ClassStudentCount[];
}

export interface RecentNoticeItem {
  id: number;
  title: string;
  notice_type: string;
  item_type?: string;  // "notice" | "holiday"
  published_at: string | null;
  priority: string | null;
}

export interface AdminDashboardData {
  attendance_overview: AttendanceOverview;
  lead_pipeline: LeadStatusCount[];
  fee_collection: FeeCollectionSummary;
  student_snapshot: StudentSnapshot;
  recent_notices: RecentNoticeItem[];
}

export interface AssignedClassInfo {
  class_id: number;
  class_name: string;
  division_id: number;
  division_name: string;
  student_count: number;
  boys_count: number;
  girls_count: number;
  new_this_month: number;
  designation?: string;
  subject_id?: number | null;
  subject_name?: string | null;
}

export interface AbsenteeDetail {
  student_id: number;
  student_name: string;
  class_name: string;
  division_name: string;
  remarks: string | null;
}

export interface WeeklyTrendPoint {
  date: string;
  present_rate: number;
}

export interface TeacherHomeworkItem {
  id: number;
  title: string;
  subject_name: string | null;
  class_name: string | null;
  division_name: string | null;
  assigned_date: string | null;
  submission_date: string | null;
  status: string;
}

export interface TeacherDashboardData {
  assigned_classes: AssignedClassInfo[];
  today_attendance: AttendanceOverview;
  absentees_list: AbsenteeDetail[];
  weekly_trend: WeeklyTrendPoint[];
  recent_notices: RecentNoticeItem[];
  recent_homework: TeacherHomeworkItem[];
  dashboard_mode?: "full" | "subject_focused";
  class_teacher_slot_count?: number;
  subject_teacher_slot_count?: number;
  can_mark_attendance?: boolean;
}

export interface StudentProfileInfo {
  student_id: number;
  student_name: string;
  roll_no: string | null;
  admission_no: string | null;
  class_name: string | null;
  division_name: string | null;
  photo_url: string | null;
  parent_name: string | null;
  parent_phone: string | null;
  admission_date: string | null;
}

export interface StudentAttendanceSummary {
  present: number;
  absent: number;
  half_day: number;
  leave: number;
  percentage: number;
}

export interface StudentFeeStatus {
  total_fee: number;
  total_paid: number;
  total_balance: number;
  is_overdue: boolean;
  next_due_date: string | null;
}

export interface StudentFeeInstallmentItem {
  invoice_id: number;
  label: string;
  due_date: string | null;
  total_amount: number;
  paid_amount: number;
  due_amount: number;
  fee_status: "paid" | "pending" | "overdue";
}

export interface StudentFeeWidgets {
  academic_year_id: number | null;
  total_fee: number;
  paid_fee: number;
  pending_fee: number;
  overdue_fee: number;
  total_due: number;
  paid_percentage: number;
  installments: StudentFeeInstallmentItem[];
}

export interface StudentHomeworkSummary {
  pending_count: number;
  total_count: number;
}

export interface StudentDashboardData {
  profile: StudentProfileInfo;
  attendance: StudentAttendanceSummary;
  fee_status: StudentFeeStatus;
  class_teacher: string | null;
  homework: StudentHomeworkSummary;
  today_homework?: TeacherHomeworkItem[];
  recent_notices: RecentNoticeItem[];
}

export interface DashboardResponse {
  role: "SYSTEM_ADMIN" | "TENANT_ADMIN" | "TEACHER" | "STUDENT";
  data: AdminDashboardData | TeacherDashboardData | StudentDashboardData | null;
}

export interface DashboardFetchParams {
  /** Global date range (fallback when no section-specific range is provided) */
  startDate?: string;
  endDate?: string;
  /** Attendance section — specific date range */
  attStart?: string;
  attEnd?: string;
  /** Fee section — specific date range */
  feeStart?: string;
  feeEnd?: string;
}

const dashboardService = {
  async getDashboardData(params: DashboardFetchParams = {}): Promise<DashboardResponse> {
    const { data } = await axiosInstance.get<DashboardResponse>("/api/dashboard/me", {
      params: {
        start_date: params.startDate,
        end_date: params.endDate,
        att_start_date: params.attStart,
        att_end_date: params.attEnd,
        fee_start_date: params.feeStart,
        fee_end_date: params.feeEnd,
      },
    });
    return data;
  },

  /** Fetch ONLY attendance overview — fast, card-specific endpoint. */
  async getAttendanceCard(startDate?: string, endDate?: string, classId?: number): Promise<AttendanceOverview> {
    const { data } = await axiosInstance.get<AttendanceOverview>("/api/dashboard/attendance", {
      params: { start_date: startDate, end_date: endDate, class_id: classId },
    });
    return data;
  },

  /** Fetch ONLY fee collection summary — fast, card-specific endpoint. */
  async getFeesCard(startDate?: string, endDate?: string): Promise<FeeCollectionSummary> {
    const { data } = await axiosInstance.get<FeeCollectionSummary>("/api/dashboard/fees", {
      params: { start_date: startDate, end_date: endDate },
    });
    return data;
  },

  /** Logged-in student's own fee widgets for one academic year. */
  async getStudentFeeWidgets(academicYearId?: number): Promise<StudentFeeWidgets> {
    const { data } = await axiosInstance.get<StudentFeeWidgets>("/api/dashboard/student-fee-widgets", {
      params: { academic_year_id: academicYearId },
    });
    if (!data || typeof data !== "object" || typeof data.total_fee !== "number") {
      throw new Error("Unexpected response from /api/dashboard/student-fee-widgets");
    }
    return {
      ...data,
      installments: Array.isArray(data.installments) ? data.installments : [],
    };
  },

  /** Admin fee widgets (collection summary + collections & upcoming dues) for one academic year. */
  async getFeeOverview(academicYearId?: number): Promise<AdminFeeOverview> {
    const { data } = await axiosInstance.get<AdminFeeOverview>("/api/dashboard/fee-overview", {
      params: { academic_year_id: academicYearId },
    });
    // A 200 with a non-JSON body (e.g. an SPA fallback page) must surface as an error, not crash the cards.
    if (!data || typeof data !== "object" || typeof data.total_fee !== "number") {
      throw new Error("Unexpected response from /api/dashboard/fee-overview");
    }
    return {
      ...data,
      upcoming_dues: Array.isArray(data.upcoming_dues) ? data.upcoming_dues : [],
    };
  },
};

export default dashboardService;
