"""بيانات تجريبية للاختبارات الآلية فقط — لا يستوردها التطبيق إطلاقاً."""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta

from werkzeug.security import generate_password_hash

from attendance.db import execute, get_db, insert, query_one, set_setting
from attendance.services import approve_correction, employee_schedule, is_holiday, recompute_range
from attendance.utils import combine, is_workday, now, shift_bounds, today


def _d(value: date) -> str:
    return value.isoformat()


def seed_demo() -> None:
    db = get_db()
    existing = db.execute("SELECT COUNT(*) AS n FROM companies").fetchone()
    if existing and existing["n"]:
        return

    rnd = random.Random(42)
    company_id = insert(
        "INSERT INTO companies (name, timezone) VALUES (?, ?)",
        ("شركة النور للتكنولوجيا", "Asia/Riyadh"),
    )
    set_setting(company_id, "company_display_name", "شركة النور للتكنولوجيا")

    branch_hq = insert(
        "INSERT INTO branches (company_id, name, address, timezone, workdays) VALUES (?, ?, ?, ?, ?)",
        (company_id, "الرياض - المقر الرئيسي", "طريق الملك فهد، الرياض", "Asia/Riyadh", "7,1,2,3,4"),
    )
    branch_jed = insert(
        "INSERT INTO branches (company_id, name, address, timezone, workdays) VALUES (?, ?, ?, ?, ?)",
        (company_id, "جدة - فرع الغرب", "شارع التحلية، جدة", "Asia/Riyadh", "7,1,2,3,4"),
    )

    dept_defs = [
        (branch_hq, "تقنية المعلومات"),
        (branch_hq, "الموارد البشرية"),
        (branch_hq, "المبيعات"),
        (branch_hq, "التشغيل"),
        (branch_hq, "المالية"),
        (branch_jed, "المبيعات"),
        (branch_jed, "التشغيل"),
    ]
    depts = {}
    for branch_id, name in dept_defs:
        depts[(branch_id, name)] = insert(
            "INSERT INTO departments (company_id, branch_id, name) VALUES (?, ?, ?)",
            (company_id, branch_id, name),
        )

    schedule_day = insert(
        """INSERT INTO work_schedules
           (company_id, name, start_time, end_time, grace_minutes, break_minutes, workdays, overtime_after_minutes)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (company_id, "الوردية الصباحية", "08:00", "17:00", 15, 60, "7,1,2,3,4", 30),
    )
    schedule_evening = insert(
        """INSERT INTO work_schedules
           (company_id, name, start_time, end_time, grace_minutes, break_minutes, workdays, overtime_after_minutes)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (company_id, "الوردية المسائية", "16:00", "00:00", 15, 45, "7,1,2,3,4", 30),
    )
    schedule_night = insert(
        """INSERT INTO work_schedules
           (company_id, name, start_time, end_time, grace_minutes, break_minutes, workdays, overtime_after_minutes)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (company_id, "الوردية الليلية", "22:00", "06:00", 20, 45, "7,1,2,3,4", 30),
    )

    leave_annual = insert(
        "INSERT INTO leave_types (company_id, name, annual_quota_days, requires_document, paid) VALUES (?, ?, ?, ?, ?)",
        (company_id, "إجازة سنوية", 21, 0, 1),
    )
    leave_sick = insert(
        "INSERT INTO leave_types (company_id, name, annual_quota_days, requires_document, paid) VALUES (?, ?, ?, ?, ?)",
        (company_id, "إجازة مرضية", 30, 1, 1),
    )
    leave_emergency = insert(
        "INSERT INTO leave_types (company_id, name, annual_quota_days, requires_document, paid) VALUES (?, ?, ?, ?, ?)",
        (company_id, "إجازة طارئة", 5, 1, 1),
    )

    employees_data = [
        ("EMP-001", "محمد القحطاني", branch_hq, "تقنية المعلومات", "مطور برمجيات أول", "2019-03-12", schedule_day, "full", 1),
        ("EMP-002", "سارة العتيبي", branch_hq, "الموارد البشرية", "أخصائية موارد بشرية", "2020-08-02", schedule_day, "full", 1),
        ("EMP-003", "خالد الحربي", branch_hq, "تقنية المعلومات", "مدير قسم التقنية", "2017-01-15", schedule_day, "full", 1),
        ("EMP-004", "نورة الدوسري", branch_hq, "المالية", "محاسبة", "2021-06-20", schedule_day, "full", 1),
        ("EMP-005", "عبدالله الشمري", branch_hq, "المبيعات", "تنفيذي مبيعات", "2022-02-01", schedule_evening, "full", 0),
        ("EMP-006", "ريم السبيعي", branch_hq, "التشغيل", "مشرفة تشغيل", "2018-11-11", schedule_night, "full", 1),
        ("EMP-007", "فهد المطيري", branch_hq, "تقنية المعلومات", "مهندس شبكات", "2020-05-05", schedule_day, "full", 1),
        ("EMP-008", "هند الزهراني", branch_hq, "الموارد البشرية", "أخصائية توظيف", "2023-01-09", schedule_day, "full", 0),
        ("EMP-009", "يوسف الغامدي", branch_jed, "المبيعات", "مدير مبيعات الغرب", "2016-09-01", schedule_day, "full", 1),
        ("EMP-010", "لمى الحارثي", branch_jed, "التشغيل", "منسقة عمليات", "2022-07-17", schedule_day, "part", 0),
        ("EMP-011", "سعد البلوي", branch_jed, "المبيعات", "ممثل خدمة عملاء", "2024-02-19", schedule_evening, "full", 0),
        ("EMP-012", "أمل العنزي", branch_hq, "المبيعات", "أخصائية مبيعات", "2023-10-03", schedule_day, "full", 0),
    ]

    employees: list[dict] = []
    pin_hash = generate_password_hash("1234")
    for no, name, branch_id, dept_name, title, hire, schedule_id, etype, consent in employees_data:
        dept_id = depts[(branch_id, dept_name)]
        emp_id = insert(
            """INSERT INTO employees
               (company_id, branch_id, department_id, employee_no, full_name, phone, email,
                job_title, hire_date, status, employment_type, pin_hash, face_consent, face_consent_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)""",
            (
                company_id, branch_id, dept_id, no, name,
                f"05{50000000 + int(no[-3:]) * 137:08d}",
                f"{no.lower()}@alnoor.example",
                title, hire, etype, pin_hash, consent,
                (now() - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S") if consent else None,
            ),
        )
        insert(
            """INSERT INTO employee_shift_assignments
               (company_id, employee_id, schedule_id, effective_from, created_by)
               VALUES (?, ?, ?, ?, NULL)""",
            (company_id, emp_id, schedule_id, _d(today() - timedelta(days=120))),
        )
        # لا نُنشئ قوالب وجه وهمية: يسجّل الموظف وجهه فعلياً من صفحة التحقق البيومتري.
        employees.append({
            "id": emp_id, "no": no, "name": name, "branch_id": branch_id,
            "dept_id": dept_id, "schedule_id": schedule_id, "consent": consent,
        })

    # المستخدمون
    users = [
        ("admin", "Admin@123", "مدير النظام", "admin", branch_hq, depts[(branch_hq, "تقنية المعلومات")], None),
        ("hr", "Hr@12345", "سارة العتيبي", "hr", branch_hq, depts[(branch_hq, "الموارد البشرية")], employees[1]["id"]),
        ("manager", "Manager@123", "خالد الحربي", "manager", branch_hq, depts[(branch_hq, "تقنية المعلومات")], employees[2]["id"]),
        ("employee", "Employee@123", "محمد القحطاني", "employee", branch_hq, depts[(branch_hq, "تقنية المعلومات")], employees[0]["id"]),
        ("auditor", "Audit@123", "نورة الدوسري", "auditor", branch_hq, depts[(branch_hq, "المالية")], employees[3]["id"]),
    ]
    for username, password, full_name, role, branch_id, dept_id, emp_id in users:
        insert(
            """INSERT INTO users
               (company_id, branch_id, department_id, employee_id, username, password_hash, full_name, role, active)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (company_id, branch_id, dept_id, emp_id, username, generate_password_hash(password), full_name, role),
        )

    # الأجهزة
    insert(
        "INSERT INTO devices (company_id, branch_id, name, code, kind, active) VALUES (?, ?, ?, ?, 'kiosk', 1)",
        (company_id, branch_hq, "جهاز حضور المقر الرئيسي", "KIOSK-HQ-01"),
    )
    insert(
        "INSERT INTO devices (company_id, branch_id, name, code, kind, active) VALUES (?, ?, ?, ?, 'kiosk', 1)",
        (company_id, branch_jed, "جهاز حضور فرع جدة", "KIOSK-JED-01"),
    )

    # العطلات الرسمية
    year = today().year
    for name, md in (("اليوم الوطني", (9, 23)), ("يوم التأسيس", (2, 22))):
        insert(
            "INSERT INTO holidays (company_id, branch_id, name, date) VALUES (?, NULL, ?, ?)",
            (company_id, name, f"{year:04d}-{md[0]:02d}-{md[1]:02d}"),
        )
    insert(
        "INSERT INTO holidays (company_id, branch_id, name, date) VALUES (?, NULL, ?, ?)",
        (company_id, "عطلة الشركة السنوية", _d(today() - timedelta(days=9))),
    )

    # إجازة معتمدة اليوم + إجازة معلقة
    leave_start = today()
    leave_end = today() + timedelta(days=1)
    approved_leave_id = insert(
        """INSERT INTO leave_requests
           (company_id, employee_id, leave_type_id, start_date, end_date, days, reason, status, decided_by, decided_at)
           VALUES (?, ?, ?, ?, ?, 2, ?, 'approved', 2, ?)""",
        (company_id, employees[4]["id"], leave_annual, _d(leave_start), _d(leave_end),
         "إجازة عائلية قصيرة", now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    insert(
        "INSERT INTO leave_balances (company_id, employee_id, leave_type_id, year, entitled_days, used_days) VALUES (?, ?, ?, ?, 21, 2)",
        (company_id, employees[4]["id"], leave_annual, leave_start.year),
    )
    pending_leave_start = today() + timedelta(days=7)
    pending_leave_end = today() + timedelta(days=9)
    insert(
        """INSERT INTO leave_requests
           (company_id, employee_id, leave_type_id, start_date, end_date, days, reason, status)
           VALUES (?, ?, ?, ?, ?, 3, ?, 'pending')""",
        (company_id, employees[1]["id"], leave_annual, _d(pending_leave_start),
         _d(pending_leave_end), "سفر عائلي"),
    )

    # العمل الإضافي
    insert(
        """INSERT INTO overtime_requests
           (company_id, employee_id, work_date, start_time, end_time, hours, reason, status)
           VALUES (?, ?, ?, ?, ?, 2, ?, 'pending')""",
        (company_id, employees[3]["id"], _d(today() - timedelta(days=2)), "17:00", "19:00",
         "إقفال الحسابات الشهرية"),
    )
    insert(
        """INSERT INTO overtime_requests
           (company_id, employee_id, work_date, start_time, end_time, hours, reason, status, decided_by, decided_at)
           VALUES (?, ?, ?, ?, ?, 2.5, ?, 'approved', 2, ?)""",
        (company_id, employees[0]["id"], _d(today() - timedelta(days=4)), "17:00", "19:30",
         "إطلاق نسخة جديدة", now().strftime("%Y-%m-%d %H:%M:%S")),
    )

    # أحداث الحضور التاريخية
    for emp in employees:
        scheduled = query_one("SELECT * FROM work_schedules WHERE id = ?", (emp["schedule_id"],))
        for offset in range(1, 22):
            d = today() - timedelta(days=offset)
            if not is_workday(scheduled["workdays"], d):
                continue
            if is_holiday(company_id, emp["branch_id"], d):
                continue
            leave = query_one(
                """SELECT id FROM leave_requests WHERE employee_id = ? AND status = 'approved'
                   AND start_date <= ? AND end_date >= ?""",
                (emp["id"], _d(d), _d(d)),
            )
            if leave:
                continue
            if rnd.random() < 0.06:
                continue
            start, end = shift_bounds(d, scheduled["start_time"], scheduled["end_time"])
            late_offset = rnd.choice([-8, -4, 0, 2, 6, 10, 14, 22, 35])
            in_dt = start + timedelta(minutes=late_offset)
            out_offset = rnd.choice([-25, -10, -3, 0, 5, 15, 30, 45, 70])
            out_dt = end + timedelta(minutes=out_offset)
            method = "face" if emp["consent"] and rnd.random() < 0.45 else ("kiosk" if rnd.random() < 0.5 else "web")
            source = "face" if method == "face" else ("kiosk" if method == "kiosk" else "web")
            verification = "verified" if method != "kiosk" else "verified"
            missing_out = rnd.random() < 0.05
            if emp["no"] == "EMP-003" and offset == 1:
                missing_out = True
            insert(
                """INSERT INTO attendance_events
                   (company_id, employee_id, event_type, event_time, source, verification_method,
                    verification_status, work_date, ip)
                   VALUES (?, ?, 'in', ?, ?, ?, ?, ?, '127.0.0.1')""",
                (company_id, emp["id"], in_dt.strftime("%Y-%m-%d %H:%M:%S"), source, method,
                 verification, _d(d)),
            )
            if not missing_out:
                insert(
                    """INSERT INTO attendance_events
                       (company_id, employee_id, event_type, event_time, source, verification_method,
                        verification_status, work_date, ip)
                       VALUES (?, ?, 'out', ?, ?, ?, ?, ?, '127.0.0.1')""",
                    (company_id, emp["id"], out_dt.strftime("%Y-%m-%d %H:%M:%S"), source, method,
                     verification, _d(d)),
                )

    # أحداث اليوم
    current = now()
    today_absent = {"EMP-008"}
    for emp in employees:
        if emp["no"] in today_absent:
            continue
        leave = query_one(
            """SELECT id FROM leave_requests WHERE employee_id = ? AND status = 'approved'
               AND start_date <= ? AND end_date >= ?""",
            (emp["id"], _d(today()), _d(today())),
        )
        if leave:
            continue
        scheduled = query_one("SELECT * FROM work_schedules WHERE id = ?", (emp["schedule_id"],))
        start, end = shift_bounds(today(), scheduled["start_time"], scheduled["end_time"])
        if current < start:
            continue
        offsets = {1: 6, 2: 18, 3: 2, 4: 28, 5: 0, 6: 0, 7: 12, 9: 4, 10: 39, 11: 10, 12: 0}
        offset = offsets.get(int(emp["no"][-3:]), 5)
        in_dt = start + timedelta(minutes=offset)
        if in_dt > current:
            in_dt = max(start, current - timedelta(minutes=5))
        method = "face" if emp["consent"] else "web"
        source = "face" if emp["consent"] else "web"
        insert(
            """INSERT INTO attendance_events
               (company_id, employee_id, event_type, event_time, source, verification_method,
                verification_status, work_date, ip)
               VALUES (?, ?, 'in', ?, ?, ?, 'verified', ?, '127.0.0.1')""",
            (company_id, emp["id"], in_dt.strftime("%Y-%m-%d %H:%M:%S"), source, method, _d(today())),
        )
        # الورديات المسائية مستمرة، والصباحية انتهت
        if current >= end:
            if emp["no"] == "EMP-007":
                continue  # يظهر كمن لم يسجل الانصراف
            out_dt = end + timedelta(minutes=(offset % 4) * 7 - 5)
            if out_dt > current:
                out_dt = current - timedelta(minutes=3)
            insert(
                """INSERT INTO attendance_events
                   (company_id, employee_id, event_type, event_time, source, verification_method,
                    verification_status, work_date, ip)
                   VALUES (?, ?, 'out', ?, ?, ?, 'verified', ?, '127.0.0.1')""",
                (company_id, emp["id"], out_dt.strftime("%Y-%m-%d %H:%M:%S"), source, method, _d(today())),
            )

    # طلب تصحيح معلق (EMP-003 أمس)
    insert(
        """INSERT INTO correction_requests
           (company_id, employee_id, work_date, request_type, proposed_in, proposed_out, reason, status)
           VALUES (?, ?, ?, 'missing_out', NULL, ?, ?, 'pending')""",
        (company_id, employees[2]["id"], _d(today() - timedelta(days=1)),
         "17:10", "نسيت تسجيل الانصراف بسبب اجتماع طارئ"),
    )

    # طلب تصحيح معتمد سابقاً (EMP-009)
    old_day = today() - timedelta(days=3)
    approved_req = insert(
        """INSERT INTO correction_requests
           (company_id, employee_id, work_date, request_type, proposed_in, proposed_out, reason,
            status, decided_by, decided_at, decision_note)
           VALUES (?, ?, ?, 'edit', ?, ?, ?, 'approved', 2, ?, ?)""",
        (company_id, employees[8]["id"], _d(old_day), "08:00", "17:30",
         "تصحيح خطأ في تسجيل الخروج", now().strftime("%Y-%m-%d %H:%M:%S"), "تم التحقق من المدير"),
    )
    admin = dict(query_one("SELECT * FROM users WHERE username = 'hr'"))
    approve_correction(approved_req, admin, True, "اعتماد تجريبي موثق")

    # إعادة احتساب الملخصات
    for emp in employees:
        recompute_range(emp["id"], today() - timedelta(days=21), today())

    # إشعارات
    hr_id = query_one("SELECT id FROM users WHERE username = 'hr'")["id"]
    admin_id = query_one("SELECT id FROM users WHERE username = 'admin'")["id"]
    user_notifications = [
        (hr_id, "طلبات بانتظار الاعتماد", "لديك طلب إجازة وطلب تصحيح وطلب عمل إضافي بانتظار المراجعة.", "warning"),
        (admin_id, "مرحباً بك في نظام الحضور", "تم إنشاء بيانات تجريبية كاملة. راجع الإعدادات وسياسات الدوام.", "info"),
    ]
    for uid, title, body, kind in user_notifications:
        insert(
            "INSERT INTO notifications (company_id, user_id, title, body, kind) VALUES (?, ?, ?, ?, ?)",
            (company_id, uid, title, body, kind),
        )
    insert(
        "INSERT INTO notifications (company_id, employee_id, title, body, kind) VALUES (?, ?, ?, ?, ?)",
        (company_id, employees[0]["id"], "تذكير بتسجيل الانصراف", "يرجى تسجيل الانصراف في نهاية الدوام.", "info"),
    )

    execute(
        """INSERT INTO audit_logs (company_id, user_id, username, action, entity, entity_id, new_value)
           VALUES (?, 1, 'system', 'seed', 'database', 'demo', 'تهيئة بيانات تجريبية')""",
        (company_id,),
    )
    db.commit()
