from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from flask import request

from .db import execute, get_settings, insert, query, query_one
from .utils import (
    combine, count_working_days, fmt_minutes, is_workday, now, now_str, parse_date,
    parse_dt, safe_float, shift_bounds, today, today_str, workdays_list,
)


# ---------------------------------------------------------------------------
# سجل التدقيق والإشعارات
# ---------------------------------------------------------------------------

def _json(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, (list, tuple)):
        return json.dumps(list(value), ensure_ascii=False, default=str)
    return str(value)


def audit(company_id: int, user, action: str, entity: str, entity_id=None,
          old=None, new=None, ip: str | None = None) -> None:
    try:
        if ip is None:
            try:
                ip = request.remote_addr
            except RuntimeError:
                ip = None
        execute(
            """INSERT INTO audit_logs
               (company_id, user_id, username, action, entity, entity_id, old_value, new_value, ip)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                company_id,
                user["id"] if user else None,
                user["username"] if user else "system",
                action,
                entity,
                str(entity_id) if entity_id is not None else None,
                _json(old),
                _json(new),
                ip,
            ),
        )
    except Exception:
        # لا نفشل العملية الأساسية بسبب تعذر كتابة سجل التدقيق
        pass


def notify(company_id: int, title: str, body: str = "", kind: str = "info",
           user_id: int | None = None, employee_id: int | None = None) -> None:
    execute(
        """INSERT INTO notifications (company_id, user_id, employee_id, title, body, kind)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (company_id, user_id, employee_id, title, body, kind),
    )


def notify_employee(company_id: int, employee_id: int, title: str, body: str = "", kind: str = "info") -> None:
    users = query(
        "SELECT id FROM users WHERE company_id = ? AND employee_id = ? AND active = 1",
        (company_id, employee_id),
    )
    if users:
        for row in users:
            notify(company_id, title, body, kind, user_id=row["id"])
    else:
        notify(company_id, title, body, kind, employee_id=employee_id)


def notify_roles(company_id: int, roles: tuple[str, ...], title: str, body: str = "",
                 kind: str = "info", exclude_user_id: int | None = None) -> None:
    placeholders = ",".join("?" for _ in roles)
    rows = query(
        f"SELECT id FROM users WHERE company_id = ? AND active = 1 AND role IN ({placeholders})",
        (company_id, *roles),
    )
    for row in rows:
        if exclude_user_id and row["id"] == exclude_user_id:
            continue
        notify(company_id, title, body, kind, user_id=row["id"])


def unread_notifications_count(user) -> int:
    if not user:
        return 0
    row = query_one(
        """SELECT COUNT(*) AS n FROM notifications
           WHERE company_id = ? AND read_at IS NULL
             AND (user_id = ? OR (user_id IS NULL AND employee_id = ?))""",
        (user["company_id"], user["id"], user.get("employee_id")),
    )
    return row["n"] if row else 0


# ---------------------------------------------------------------------------
# نطاق البيانات (عزل الشركات والمديرين)
# ---------------------------------------------------------------------------

def scope_condition(user, alias: str = "e") -> tuple[str, list]:
    if user["role"] in {"admin", "hr", "auditor"}:
        return f" AND {alias}.company_id = ?", [user["company_id"]]
    if user["role"] == "manager":
        sql = f" AND {alias}.company_id = ? AND {alias}.branch_id = ?"
        params: list = [user["company_id"], user["branch_id"]]
        if user.get("department_id"):
            sql += f" AND {alias}.department_id = ?"
            params.append(user["department_id"])
        return sql, params
    if user["role"] == "employee":
        return f" AND {alias}.id = ?", [user.get("employee_id") or 0]
    return f" AND {alias}.company_id = ?", [user["company_id"]]


def scoped_employees(user, include_archived: bool = False) -> list:
    where, params = scope_condition(user, "e")
    sql = """
        SELECT e.*, b.name AS branch_name, d.name AS department_name,
               (SELECT s.name FROM employee_shift_assignments a
                JOIN work_schedules s ON s.id = a.schedule_id
                WHERE a.employee_id = e.id
                ORDER BY a.effective_from DESC, a.id DESC LIMIT 1) AS schedule_name
        FROM employees e
        LEFT JOIN branches b ON b.id = e.branch_id
        LEFT JOIN departments d ON d.id = e.department_id
        WHERE 1 = 1
    """ + where
    if not include_archived:
        sql += " AND e.status = 'active'"
    sql += " ORDER BY e.full_name"
    return [dict(r) for r in query(sql, params)]


def get_visible_employee(user, employee_id: int) -> dict | None:
    where, params = scope_condition(user, "e")
    row = query_one(
        """SELECT e.*, b.name AS branch_name, d.name AS department_name
           FROM employees e
           LEFT JOIN branches b ON b.id = e.branch_id
           LEFT JOIN departments d ON d.id = e.department_id
           WHERE e.id = ?""" + where,
        (employee_id, *params),
    )
    return dict(row) if row else None


def can_access_employee(user, employee_id: int) -> bool:
    return get_visible_employee(user, employee_id) is not None


def visible_user_ids_for_approval(user) -> tuple[str, list]:
    return scope_condition(user, "e")


# ---------------------------------------------------------------------------
# الجداول والورديات
# ---------------------------------------------------------------------------

def employee_schedule(employee_id: int, d: date):
    row = query_one(
        """SELECT s.*, a.effective_from, a.effective_to
           FROM employee_shift_assignments a
           JOIN work_schedules s ON s.id = a.schedule_id
           WHERE a.employee_id = ? AND a.effective_from <= ?
             AND (a.effective_to IS NULL OR a.effective_to >= ?)
             AND s.active = 1
           ORDER BY a.effective_from DESC, a.id DESC LIMIT 1""",
        (employee_id, d.isoformat(), d.isoformat()),
    )
    return dict(row) if row else None


def employee_workdays(employee: dict, d: date) -> str:
    schedule = employee_schedule(employee["id"], d)
    if schedule:
        return schedule["workdays"]
    branch = query_one("SELECT workdays FROM branches WHERE id = ?", (employee["branch_id"],))
    return branch["workdays"] if branch else "7,1,2,3,4"


def is_holiday(company_id: int, branch_id: int | None, d: date) -> dict | None:
    row = query_one(
        """SELECT * FROM holidays
           WHERE company_id = ? AND date = ? AND (branch_id IS NULL OR branch_id = ?)
           ORDER BY branch_id DESC LIMIT 1""",
        (company_id, d.isoformat(), branch_id or 0),
    )
    return dict(row) if row else None


def approved_leave(employee_id: int, d: date) -> dict | None:
    row = query_one(
        """SELECT lr.*, lt.name AS leave_type_name
           FROM leave_requests lr
           JOIN leave_types lt ON lt.id = lr.leave_type_id
           WHERE lr.employee_id = ? AND lr.status = 'approved'
             AND lr.start_date <= ? AND lr.end_date >= ?
           ORDER BY lr.id DESC LIMIT 1""",
        (employee_id, d.isoformat(), d.isoformat()),
    )
    return dict(row) if row else None


def resolve_work_date(employee_id: int, company_id: int, at: datetime) -> date:
    """يحدد تاريخ الوردية الصحيح مع دعم الورديات التي تعبر منتصف الليل."""
    best: tuple[date, datetime, datetime] | None = None
    for delta in (-1, 0, 1):
        d = at.date() + timedelta(days=delta)
        schedule = employee_schedule(employee_id, d)
        if not schedule:
            continue
        start, end = shift_bounds(d, schedule["start_time"], schedule["end_time"])
        window_start = start - timedelta(hours=4)
        window_end = end + timedelta(hours=6)
        if window_start <= at <= window_end:
            if best is None or d > best[0]:
                best = (d, start, end)
    if best:
        return best[0]
    return at.date()


# ---------------------------------------------------------------------------
# احتساب ملخص اليوم
# ---------------------------------------------------------------------------

def compute_summary(employee: dict, d: date, persist: bool = True) -> dict:
    company_id = employee["company_id"]
    settings = get_settings(company_id)
    schedule = employee_schedule(employee["id"], d)
    holiday = is_holiday(company_id, employee.get("branch_id"), d)
    leave = approved_leave(employee["id"], d)
    branch = query_one("SELECT workdays FROM branches WHERE id = ?", (employee["branch_id"],))
    workdays = schedule["workdays"] if schedule else (branch["workdays"] if branch else "7,1,2,3,4")
    workday = is_workday(workdays, d) and not holiday

    start_dt = end_dt = None
    scheduled_minutes = 0
    break_planned = 0
    grace = 0
    if schedule:
        start_dt, end_dt = shift_bounds(d, schedule["start_time"], schedule["end_time"])
        break_planned = int(schedule["break_minutes"] or 0)
        grace = int(schedule["grace_minutes"] or 0)
        scheduled_minutes = max(0, int((end_dt - start_dt).total_seconds() // 60) - break_planned)

    events = [dict(r) for r in query(
        """SELECT * FROM attendance_events WHERE employee_id = ? AND work_date = ?
           ORDER BY event_time, id""",
        (employee["id"], d.isoformat()),
    )]
    override = query_one(
        "SELECT * FROM attendance_overrides WHERE employee_id = ? AND work_date = ?",
        (employee["id"], d.isoformat()),
    )
    override = dict(override) if override else None

    override_in = parse_dt(override["override_in"]) if override and override.get("override_in") else None
    override_out = parse_dt(override["override_out"]) if override and override.get("override_out") else None

    punches: list[tuple[datetime, str]] = []
    for ev in events:
        dt = parse_dt(ev["event_time"])
        if dt:
            punches.append((dt, ev["event_type"]))

    if override_in:
        punches = [(t, typ) for t, typ in punches if typ != "in" or t >= override_in]
        if not any(typ == "in" and t == override_in for t, typ in punches):
            punches.insert(0, (override_in, "in"))
    if override_out:
        punches = [(t, typ) for t, typ in punches if typ != "out" or t <= override_out]
        if not any(typ == "out" and t == override_out for t, typ in punches):
            punches.append((override_out, "out"))
    punches.sort(key=lambda x: x[0])

    first_in: datetime | None = None
    last_out: datetime | None = None
    for t, typ in punches:
        if typ == "in" and first_in is None:
            first_in = t
        if typ == "out":
            last_out = t

    worked = 0
    open_in: datetime | None = None
    pairs = 0
    for t, typ in punches:
        if typ == "in":
            if open_in is None:
                open_in = t
        elif typ == "out" and open_in is not None:
            if t > open_in:
                worked += int((t - open_in).total_seconds() // 60)
                pairs += 1
            open_in = None

    in_progress = False
    if open_in is not None and d == today() and last_out is None:
        elapsed = int((now() - open_in).total_seconds() // 60)
        if 0 < elapsed <= 16 * 60:
            worked += elapsed
            in_progress = True

    break_actual = 0
    if pairs == 1 and first_in and last_out:
        span = int((last_out - first_in).total_seconds() // 60)
        if settings.get("auto_deduct_break") == "1" and break_planned and span > break_planned:
            worked = max(0, worked - break_planned)
            break_actual = break_planned
    elif pairs > 1 and first_in and last_out:
        span = int((last_out - first_in).total_seconds() // 60)
        break_actual = max(0, span - worked)

    late = 0
    if first_in and start_dt:
        late = max(0, int((first_in - (start_dt + timedelta(minutes=grace))).total_seconds() // 60))
    early = 0
    if last_out and end_dt and last_out < end_dt:
        early = int((end_dt - last_out).total_seconds() // 60)
    overtime = 0
    if last_out and end_dt and last_out > end_dt:
        overtime = int((last_out - end_dt).total_seconds() // 60)
    if not workday and worked:
        overtime = max(overtime, worked)

    short = 0
    if last_out and not in_progress and scheduled_minutes:
        short = max(0, scheduled_minutes - worked)

    if d > today():
        status = "pending"
    elif holiday and not events:
        status = "holiday"
    elif leave and not events:
        status = "leave"
    elif not workday and not events:
        status = "off"
    elif not events:
        if d < today():
            status = "absent"
        elif end_dt and now() > end_dt + timedelta(hours=2):
            status = "absent"
        else:
            status = "pending"
    elif last_out is None:
        status = "incomplete"
    elif late > 0:
        status = "late"
    else:
        status = "present"

    notes = []
    if status == "incomplete":
        notes.append("لم يُسجل الانصراف بعد" if d == today() else "سجل حضور دون انصراف")
    if status == "absent":
        notes.append("لا يوجد أي تسجيل حضور")
    if leave:
        notes.append(f"إجازة معتمدة: {leave['leave_type_name']}")
    if holiday:
        notes.append(f"عطلة رسمية: {holiday['name']}")
    if override:
        notes.append("طُبق تصحيح معتمد على السجل")
    if events and events[-1].get("verification_status") == "fallback":
        notes.append("تم التسجيل عبر مسار تحقق بديل")

    summary = {
        "company_id": company_id,
        "employee_id": employee["id"],
        "work_date": d.isoformat(),
        "schedule_id": schedule["id"] if schedule else None,
        "shift_start": start_dt.strftime("%Y-%m-%d %H:%M:%S") if start_dt else None,
        "shift_end": end_dt.strftime("%Y-%m-%d %H:%M:%S") if end_dt else None,
        "first_in": first_in.strftime("%Y-%m-%d %H:%M:%S") if first_in else None,
        "last_out": last_out.strftime("%Y-%m-%d %H:%M:%S") if last_out else None,
        "worked_minutes": worked,
        "break_minutes": break_actual,
        "late_minutes": late,
        "early_leave_minutes": early,
        "overtime_minutes": overtime,
        "short_minutes": short,
        "status": status,
        "note": " — ".join(notes),
        "in_progress": in_progress,
        "scheduled_minutes": scheduled_minutes,
        "has_events": bool(events),
        "event_count": len(events),
    }

    if persist:
        execute(
            """INSERT INTO attendance_daily_summaries
               (company_id, employee_id, work_date, schedule_id, shift_start, shift_end,
                first_in, last_out, worked_minutes, break_minutes, late_minutes,
                early_leave_minutes, overtime_minutes, short_minutes, status, note, computed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(employee_id, work_date) DO UPDATE SET
                 schedule_id = excluded.schedule_id,
                 shift_start = excluded.shift_start,
                 shift_end = excluded.shift_end,
                 first_in = excluded.first_in,
                 last_out = excluded.last_out,
                 worked_minutes = excluded.worked_minutes,
                 break_minutes = excluded.break_minutes,
                 late_minutes = excluded.late_minutes,
                 early_leave_minutes = excluded.early_leave_minutes,
                 overtime_minutes = excluded.overtime_minutes,
                 short_minutes = excluded.short_minutes,
                 status = excluded.status,
                 note = excluded.note,
                 computed_at = excluded.computed_at""",
            (
                company_id, employee["id"], d.isoformat(), summary["schedule_id"],
                summary["shift_start"], summary["shift_end"], summary["first_in"],
                summary["last_out"], worked, break_actual, late, early, overtime, short,
                status, summary["note"], now_str(),
            ),
        )
    return summary


def summary_for(employee: dict, d: date, persist: bool = True) -> dict:
    return compute_summary(employee, d, persist=persist)


def recompute_day(employee_id: int, d: date) -> None:
    employee = query_one("SELECT * FROM employees WHERE id = ?", (employee_id,))
    if employee:
        compute_summary(dict(employee), d, persist=True)


def recompute_range(employee_id: int, start: date, end: date) -> None:
    employee = query_one("SELECT * FROM employees WHERE id = ?", (employee_id,))
    if not employee:
        return
    employee = dict(employee)
    cursor = start
    while cursor <= end:
        compute_summary(employee, cursor, persist=True)
        cursor += timedelta(days=1)


def summaries_for_period(user, start: date, end: date, employee_id: int | None = None,
                         branch_id: int | None = None, department_id: int | None = None,
                         status: str | None = None, persist: bool = False) -> list[dict]:
    where, params = scope_condition(user, "e")
    sql = """SELECT e.*, b.name AS branch_name, d.name AS department_name
             FROM employees e
             LEFT JOIN branches b ON b.id = e.branch_id
             LEFT JOIN departments d ON d.id = e.department_id
             WHERE 1 = 1""" + where
    if employee_id:
        sql += " AND e.id = ?"
        params.append(employee_id)
    if branch_id:
        sql += " AND e.branch_id = ?"
        params.append(branch_id)
    if department_id:
        sql += " AND e.department_id = ?"
        params.append(department_id)
    if not (user["role"] == "employee"):
        sql += " AND e.status = 'active'"
    sql += " ORDER BY e.full_name"
    employees = [dict(r) for r in query(sql, params)]

    results: list[dict] = []
    cursor = start
    while cursor <= end:
        for employee in employees:
            summary = compute_summary(employee, cursor, persist=persist)
            item = dict(summary)
            item["employee_name"] = employee["full_name"]
            item["employee_no"] = employee["employee_no"]
            item["branch_name"] = employee["branch_name"]
            item["department_name"] = employee["department_name"]
            item["job_title"] = employee["job_title"]
            if status and item["status"] != status:
                continue
            results.append(item)
        cursor += timedelta(days=1)
    return results


# ---------------------------------------------------------------------------
# الضربات (الحضور والانصراف)
# ---------------------------------------------------------------------------

def check_punch(employee: dict, event_type: str, at: datetime,
                allow_repeat: bool = False) -> tuple[bool, str, date]:
    settings = get_settings(employee["company_id"])
    window = int(settings.get("duplicate_window_minutes", "3") or 3)
    work_date = resolve_work_date(employee["id"], employee["company_id"], at)
    if allow_repeat:
        return True, "", work_date
    recent = query(
        """SELECT * FROM attendance_events
           WHERE employee_id = ? AND work_date = ?
           ORDER BY event_time DESC, id DESC LIMIT 5""",
        (employee["id"], work_date.isoformat()),
    )
    if recent:
        last = recent[0]
        last_dt = parse_dt(last["event_time"])
        diff_minutes = abs((at - last_dt).total_seconds()) / 60 if last_dt else 999
        if diff_minutes <= window and last["event_type"] == event_type:
            label = "الحضور" if event_type == "in" else "الانصراف"
            return False, f"تم تسجيل {label} بالفعل قبل {int(diff_minutes) or 1} دقيقة. لا يُقبل التسجيل المكرر.", work_date
        if event_type == "in" and last["event_type"] == "in":
            return False, "لديك تسجيل حضور مفتوح. سجّل الانصراف أولاً قبل تسجيل حضور جديد.", work_date
        if event_type == "out" and last["event_type"] == "out":
            return False, "تم تسجيل الانصراف بالفعل. لا توجد فترة حضور مفتوحة.", work_date
        if event_type == "out" and last["event_type"] != "in":
            return False, "لا يوجد تسجيل حضور مفتوح لتسجيل الانصراف.", work_date
    elif event_type == "out":
        return False, "لا يوجد تسجيل حضور لهذا اليوم. سجّل الحضور أولاً.", work_date
    return True, "", work_date


def record_punch(employee: dict, event_type: str, source: str, method: str,
                 user=None, device_id: int | None = None, client_time: str | None = None,
                 client_event_id: str | None = None, score: float | None = None,
                 verification_status: str = "verified", note: str | None = None,
                 ip: str | None = None, at: datetime | None = None,
                 allow_repeat: bool = False) -> tuple[bool, str, int | None]:
    at = at or now()
    ok, message, work_date = check_punch(employee, event_type, at, allow_repeat=allow_repeat)
    if not ok:
        audit(
            employee["company_id"], user, "attendance.rejected", "attendance_event", None,
            new={"employee_id": employee["id"], "type": event_type, "reason": message},
            ip=ip,
        )
        return False, message, None

    if client_event_id:
        existing = query_one(
            "SELECT id FROM attendance_events WHERE employee_id = ? AND client_event_id = ?",
            (employee["id"], client_event_id),
        )
        if existing:
            return True, "تم تسجيل العملية مسبقاً (منع التكرار).", existing["id"]

    try:
        event_id = insert(
            """INSERT INTO attendance_events
               (company_id, employee_id, event_type, event_time, client_time, source,
                device_id, verification_method, verification_score, verification_status,
                work_date, client_event_id, ip, note)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                employee["company_id"], employee["id"], event_type,
                at.strftime("%Y-%m-%d %H:%M:%S"), client_time, source, device_id,
                method, score, verification_status, work_date.isoformat(),
                client_event_id, ip, note,
            ),
        )
    except Exception as exc:
        if "UNIQUE" in str(exc):
            return True, "تم تسجيل العملية مسبقاً (منع التكرار).", None
        raise

    compute_summary(employee, work_date, persist=True)
    if device_id:
        execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (now_str(), device_id))
    audit(
        employee["company_id"], user,
        "attendance.check_in" if event_type == "in" else "attendance.check_out",
        "attendance_event", event_id,
        new={"employee": employee["full_name"], "time": at.strftime("%Y-%m-%d %H:%M:%S"),
             "source": source, "method": method, "verification": verification_status},
        ip=ip,
    )
    label = "الحضور" if event_type == "in" else "الانصراف"
    return True, f"تم تسجيل {label} بنجاح الساعة {at.strftime('%H:%M')}.", event_id


def approve_correction(request_id: int, user, approve: bool, note: str = "") -> tuple[bool, str]:
    req = query_one(
        """SELECT cr.*, e.full_name, e.company_id AS emp_company, e.branch_id, e.department_id
           FROM correction_requests cr JOIN employees e ON e.id = cr.employee_id
           WHERE cr.id = ?""",
        (request_id,),
    )
    if not req:
        return False, "الطلب غير موجود."
    req = dict(req)
    if not can_access_employee(user, req["employee_id"]):
        return False, "لا تملك صلاحية على هذا الموظف."
    if req["status"] != "pending":
        return False, "تم البت في هذا الطلب مسبقاً."

    employee = query_one("SELECT * FROM employees WHERE id = ?", (req["employee_id"],))
    employee = dict(employee)
    d = parse_date(req["work_date"])
    if not d:
        return False, "تاريخ الطلب غير صالح."

    old_summary = dict(compute_summary(employee, d, persist=False))
    status = "approved" if approve else "rejected"
    execute(
        """UPDATE correction_requests SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?
           WHERE id = ?""",
        (status, user["id"], now_str(), note, request_id),
    )

    if approve:
        override_in = None
        override_out = None
        if req["request_type"] in {"missing_in", "edit"} and req["proposed_in"]:
            override_in = _time_on_date(d, req["proposed_in"])
        if req["request_type"] in {"missing_out", "edit"} and req["proposed_out"]:
            override_out = _time_on_date(d, req["proposed_out"])
        existing = query_one(
            "SELECT * FROM attendance_overrides WHERE employee_id = ? AND work_date = ?",
            (req["employee_id"], d.isoformat()),
        )
        if existing:
            override_in = override_in or existing["override_in"]
            override_out = override_out or existing["override_out"]
            execute(
                """UPDATE attendance_overrides
                   SET override_in = ?, override_out = ?, reason = ?, request_id = ?, created_by = ?
                   WHERE id = ?""",
                (override_in, override_out, req["reason"], request_id, user["id"], existing["id"]),
            )
        else:
            execute(
                """INSERT INTO attendance_overrides
                   (company_id, employee_id, work_date, override_in, override_out, reason, request_id, created_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (req["company_id"], req["employee_id"], d.isoformat(), override_in,
                 override_out, req["reason"], request_id, user["id"]),
            )
        new_summary = dict(compute_summary(employee, d, persist=True))
        for field in ("first_in", "last_out", "worked_minutes", "late_minutes",
                      "early_leave_minutes", "overtime_minutes", "status"):
            if str(old_summary.get(field)) != str(new_summary.get(field)):
                execute(
                    """INSERT INTO attendance_edits
                       (company_id, employee_id, work_date, request_id, field, old_value, new_value, reason, applied_by)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (req["company_id"], req["employee_id"], d.isoformat(), request_id,
                     field, str(old_summary.get(field) or ""), str(new_summary.get(field) or ""),
                     req["reason"], user["id"]),
                )
        notify_employee(
            req["company_id"], req["employee_id"], "تم اعتماد طلب تصحيح السجل",
            f"تم اعتماد تصحيح يوم {d.isoformat()} وسيظهر في سجل الحضور.", "success",
        )
        message = "تم اعتماد الطلب وتطبيق التصحيح مع حفظ القيم السابقة."
    else:
        notify_employee(
            req["company_id"], req["employee_id"], "تم رفض طلب تصحيح السجل",
            f"طلب تصحيح يوم {d.isoformat()} لم يُعتمد. {note}".strip(), "warning",
        )
        message = "تم رفض الطلب."

    audit(
        req["company_id"], user, "correction.approve" if approve else "correction.reject",
        "correction_request", request_id,
        old={"status": "pending"}, new={"status": status, "note": note},
    )
    return True, message


def _time_on_date(d: date, hhmm: str) -> str:
    try:
        return combine(d, str(hhmm)).strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, TypeError):
        return combine(d, "00:00").strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# الإجازات
# ---------------------------------------------------------------------------

def leave_days_count(employee: dict, start: date, end: date) -> int:
    total = 0
    cursor = start
    while cursor <= end:
        schedule = employee_schedule(employee["id"], cursor)
        workdays = schedule["workdays"] if schedule else employee_workdays(employee, cursor)
        if is_workday(workdays, cursor) and not is_holiday(employee["company_id"], employee["branch_id"], cursor):
            total += 1
        cursor += timedelta(days=1)
    return total


def ensure_leave_balance(employee: dict, leave_type: dict, year: int) -> dict:
    row = query_one(
        "SELECT * FROM leave_balances WHERE employee_id = ? AND leave_type_id = ? AND year = ?",
        (employee["id"], leave_type["id"], year),
    )
    if not row:
        insert(
            """INSERT INTO leave_balances
               (company_id, employee_id, leave_type_id, year, entitled_days, used_days, adjustment_days)
               VALUES (?, ?, ?, ?, ?, 0, 0)""",
            (employee["company_id"], employee["id"], leave_type["id"], year,
             leave_type["annual_quota_days"]),
        )
        row = query_one(
            "SELECT * FROM leave_balances WHERE employee_id = ? AND leave_type_id = ? AND year = ?",
            (employee["id"], leave_type["id"], year),
        )
    return dict(row)


def leave_balance_summary(employee: dict, year: int | None = None) -> list[dict]:
    year = year or today().year
    types = query(
        "SELECT * FROM leave_types WHERE company_id = ? AND active = 1 ORDER BY name",
        (employee["company_id"],),
    )
    result = []
    for lt in types:
        lt = dict(lt)
        bal = ensure_leave_balance(employee, lt, year)
        remaining = bal["entitled_days"] + bal["adjustment_days"] - bal["used_days"]
        result.append({**lt, **bal, "remaining_days": remaining})
    return result


def recalc_leave_used(employee_id: int, leave_type_id: int, year: int) -> None:
    row = query_one(
        """SELECT COALESCE(SUM(days), 0) AS used FROM leave_requests
           WHERE employee_id = ? AND leave_type_id = ? AND status = 'approved'
             AND substr(start_date, 1, 4) = ?""",
        (employee_id, leave_type_id, str(year)),
    )
    execute(
        """UPDATE leave_balances SET used_days = ?
           WHERE employee_id = ? AND leave_type_id = ? AND year = ?""",
        (row["used"] if row else 0, employee_id, leave_type_id, year),
    )


def approve_leave(request_id: int, user, approve: bool, note: str = "") -> tuple[bool, str]:
    req = query_one(
        """SELECT lr.*, e.full_name, e.branch_id, e.department_id
           FROM leave_requests lr JOIN employees e ON e.id = lr.employee_id
           WHERE lr.id = ?""",
        (request_id,),
    )
    if not req:
        return False, "طلب الإجازة غير موجود."
    req = dict(req)
    if not can_access_employee(user, req["employee_id"]):
        return False, "لا تملك صلاحية على هذا الموظف."
    if req["status"] != "pending":
        return False, "تم البت في هذا الطلب مسبقاً."

    status = "approved" if approve else "rejected"
    execute(
        """UPDATE leave_requests SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?
           WHERE id = ?""",
        (status, user["id"], now_str(), note, request_id),
    )
    start = parse_date(req["start_date"])
    end = parse_date(req["end_date"])
    year = start.year if start else today().year
    recalc_leave_used(req["employee_id"], req["leave_type_id"], year)
    if approve and start and end:
        employee = dict(query_one("SELECT * FROM employees WHERE id = ?", (req["employee_id"],)))
        recompute_range(req["employee_id"], start, max(end, start))
        notify_employee(
            req["company_id"], req["employee_id"], "تم اعتماد طلب الإجازة",
            f"تم اعتماد إجازتك من {start.isoformat()} إلى {end.isoformat()} ({req['days']} يوم عمل).", "success",
        )
        message = "تم اعتماد الإجازة وتحديث الرصيد."
    else:
        notify_employee(
            req["company_id"], req["employee_id"], "تم رفض طلب الإجازة",
            f"طلب الإجازة من {req['start_date']} إلى {req['end_date']} لم يُعتمد. {note}".strip(), "warning",
        )
        message = "تم رفض الإجازة."

    audit(req["company_id"], user, "leave.approve" if approve else "leave.reject",
          "leave_request", request_id, old={"status": "pending"},
          new={"status": status, "note": note})
    return True, message


# ---------------------------------------------------------------------------
# العمل الإضافي
# ---------------------------------------------------------------------------

def approve_overtime(request_id: int, user, approve: bool, note: str = "") -> tuple[bool, str]:
    req = query_one(
        """SELECT ot.*, e.full_name, e.branch_id, e.department_id
           FROM overtime_requests ot JOIN employees e ON e.id = ot.employee_id
           WHERE ot.id = ?""",
        (request_id,),
    )
    if not req:
        return False, "طلب العمل الإضافي غير موجود."
    req = dict(req)
    if not can_access_employee(user, req["employee_id"]):
        return False, "لا تملك صلاحية على هذا الموظف."
    if req["status"] != "pending":
        return False, "تم البت في هذا الطلب مسبقاً."
    status = "approved" if approve else "rejected"
    execute(
        """UPDATE overtime_requests SET status = ?, decided_by = ?, decided_at = ?, decision_note = ?
           WHERE id = ?""",
        (status, user["id"], now_str(), note, request_id),
    )
    if approve:
        notify_employee(
            req["company_id"], req["employee_id"], "تم اعتماد العمل الإضافي",
            f"تم اعتماد {req['hours']} ساعة عمل إضافي بتاريخ {req['work_date']}.", "success",
        )
        message = "تم اعتماد العمل الإضافي."
    else:
        notify_employee(
            req["company_id"], req["employee_id"], "تم رفض طلب العمل الإضافي",
            f"طلب العمل الإضافي بتاريخ {req['work_date']} لم يُعتمد. {note}".strip(), "warning",
        )
        message = "تم رفض الطلب."
    audit(req["company_id"], user, "overtime.approve" if approve else "overtime.reject",
          "overtime_request", request_id, old={"status": "pending"},
          new={"status": status, "note": note})
    return True, message


# ---------------------------------------------------------------------------
# التحقق البيومتري الفعلي (OpenCV YuNet + SFace)
# ---------------------------------------------------------------------------

def face_engine_available() -> bool:
    from .face import engine_status

    return bool(engine_status().get("available"))


def verify_face(employee: dict, frames, frame_hash: str | None = None) -> tuple[bool, str, float | None]:
    """يتحقق من الوجه مقابل القالب المخزّن. لا تُخزَّن أي صورة خام."""
    settings = get_settings(employee["company_id"])
    if settings.get("face_enabled") != "1":
        return False, "التحقق بالوجه غير مفعّل في سياسة الشركة.", None
    if not employee.get("face_consent"):
        return False, "لا توجد موافقة موثقة على استخدام البيانات البيومترية لهذا الموظف.", None
    template = query_one(
        "SELECT * FROM biometric_templates WHERE employee_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
        (employee["id"],),
    )
    if not template:
        return False, "لا يوجد قالب وجه مسجل. سجّل قالب الوجه أو استخدم المسار البديل.", None
    if not template["embedding"]:
        return False, "قالب الوجه المحفوظ قديم ولا يحتوي على بصمة صالحة. أعد تسجيل الوجه.", None
    from .face import FaceError, verify_frames

    try:
        ok, message, score = verify_frames(
            frames, template["embedding"],
            require_liveness=settings.get("face_require_liveness") == "1",
        )
    except FaceError as exc:
        return False, str(exc), None
    return ok, message, score


def enroll_biometric(employee: dict, user, consent: bool, frames=None) -> tuple[bool, str]:
    if not consent:
        return False, "يجب تسجيل موافقة صريحة قبل تفعيل التحقق بالوجه."
    from .face import FaceError, enroll_frames

    try:
        result = enroll_frames(frames)
    except FaceError as exc:
        return False, str(exc)
    execute(
        "UPDATE biometric_templates SET active = 0, revoked_at = ? WHERE employee_id = ? AND active = 1",
        (now_str(), employee["id"]),
    )
    insert(
        """INSERT INTO biometric_templates
           (company_id, employee_id, kind, template_hash, embedding, model, consent_at, active)
           VALUES (?, ?, 'face', ?, ?, 'sface-2021dec', ?, 1)""",
        (
            employee["company_id"], employee["id"], result["template_hash"],
            json.dumps(result["embedding"]), now_str(),
        ),
    )
    execute(
        "UPDATE employees SET face_consent = 1, face_consent_at = ? WHERE id = ?",
        (now_str(), employee["id"]),
    )
    audit(
        employee["company_id"], user, "biometric.enroll", "employee", employee["id"],
        new={"kind": "face", "consent": True, "samples": result["samples"],
             "quality": result["quality"], "model": "sface-2021dec"},
    )
    return True, (
        f"تم تسجيل قالب الوجه بنجاح من {result['samples']} إطارات "
        f"(جودة الالتقاط {int(result['quality'] * 100)}%). لا تُخزَّن أي صورة خام."
    )


def revoke_biometric(employee: dict, user) -> None:
    execute(
        "UPDATE biometric_templates SET active = 0, revoked_at = ? WHERE employee_id = ? AND active = 1",
        (now_str(), employee["id"]),
    )
    execute("UPDATE employees SET face_consent = 0, face_consent_at = NULL WHERE id = ?", (employee["id"],))
    audit(employee["company_id"], user, "biometric.revoke", "employee", employee["id"],
          old={"consent": True}, new={"consent": False, "revoked_at": now_str()})


# ---------------------------------------------------------------------------
# لوحة التحكم والتقارير
# ---------------------------------------------------------------------------

def dashboard_data(user) -> dict:
    employees = scoped_employees(user)
    d = today()
    summaries = []
    for employee in employees:
        summary = compute_summary(employee, d, persist=True)
        summary["employee_name"] = employee["full_name"]
        summary["employee_no"] = employee["employee_no"]
        summary["branch_name"] = employee["branch_name"]
        summary["department_name"] = employee["department_name"]
        summary["job_title"] = employee["job_title"]
        summaries.append(summary)

    counts = {"present": 0, "late": 0, "absent": 0, "leave": 0, "holiday": 0,
              "off": 0, "incomplete": 0, "pending": 0}
    missing_out = []
    late_employees = []
    for s in summaries:
        status = s["status"]
        counts[status] = counts.get(status, 0) + 1
        if status == "incomplete" or (s["first_in"] and not s["last_out"]):
            missing_out.append(s)
        if s["late_minutes"] > 0:
            late_employees.append(s)

    present_like = len([s for s in summaries if s["status"] in {"present", "late", "incomplete"}])
    expected = len([s for s in summaries if s["status"] in {"present", "late", "incomplete", "absent", "pending"}])
    absent = len([s for s in summaries if s["status"] == "absent"])
    on_leave = len([s for s in summaries if s["status"] == "leave"])
    compliance = round(present_like / expected * 100) if expected else 0

    branch_stats: dict[str, dict] = {}
    for s in summaries:
        name = s["branch_name"] or "غير محدد"
        row = branch_stats.setdefault(name, {"name": name, "total": 0, "present": 0, "late": 0,
                                             "absent": 0, "leave": 0})
        row["total"] += 1
        if s["status"] in {"present", "late", "incomplete"}:
            row["present"] += 1
        if s["status"] == "late":
            row["late"] += 1
        if s["status"] == "absent":
            row["absent"] += 1
        if s["status"] == "leave":
            row["leave"] += 1

    trend = []
    for delta in range(6, -1, -1):
        day = d - timedelta(days=delta)
        present = absent_count = late_count = 0
        for employee in employees:
            s = compute_summary(employee, day, persist=False)
            if s["status"] in {"present", "late", "incomplete"}:
                present += 1
            elif s["status"] == "absent":
                absent_count += 1
            if s["late_minutes"] > 0:
                late_count += 1
        trend.append({"date": day, "present": present, "absent": absent_count,
                      "late": late_count, "label": day.strftime("%m-%d")})
    max_present = max([t["present"] for t in trend] + [1])

    recent_where, recent_params = scope_condition(user, "e")
    recent_events = [dict(r) for r in query(
        """SELECT ev.*, e.full_name, e.employee_no, b.name AS branch_name
           FROM attendance_events ev
           JOIN employees e ON e.id = ev.employee_id
           LEFT JOIN branches b ON b.id = e.branch_id
           WHERE 1 = 1""" + recent_where + " ORDER BY ev.event_time DESC, ev.id DESC LIMIT 8",
        recent_params,
    )]

    pending = {}
    if user["role"] in {"admin", "hr", "manager"}:
        for table, key in (("leave_requests", "leaves"), ("correction_requests", "corrections"),
                           ("overtime_requests", "overtime")):
            where, params = scope_condition(user, "e")
            row = query_one(
                f"""SELECT COUNT(*) AS n FROM {table} t JOIN employees e ON e.id = t.employee_id
                    WHERE t.status = 'pending'""" + where,
                params,
            )
            pending[key] = row["n"] if row else 0
    else:
        for table, key in (("leave_requests", "leaves"), ("correction_requests", "corrections"),
                           ("overtime_requests", "overtime")):
            row = query_one(
                f"SELECT COUNT(*) AS n FROM {table} WHERE employee_id = ? AND status = 'pending'",
                (user.get("employee_id") or 0,),
            )
            pending[key] = row["n"] if row else 0

    return {
        "summaries": summaries,
        "counts": counts,
        "present_like": present_like,
        "expected": expected,
        "absent": absent,
        "on_leave": on_leave,
        "compliance": compliance,
        "missing_out": missing_out,
        "late_employees": late_employees,
        "branch_stats": sorted(branch_stats.values(), key=lambda x: x["name"]),
        "trend": trend,
        "max_trend": max_present,
        "recent_events": recent_events,
        "pending": pending,
        "date": d,
    }


def monthly_employee_stats(user, start: date, end: date, branch_id=None, department_id=None) -> list[dict]:
    where, params = scope_condition(user, "e")
    sql = """SELECT e.id, e.company_id, e.branch_id, e.department_id, e.full_name, e.employee_no,
                    e.job_title, b.name AS branch_name, d.name AS department_name
             FROM employees e
             LEFT JOIN branches b ON b.id = e.branch_id
             LEFT JOIN departments d ON d.id = e.department_id
             WHERE e.status = 'active'""" + where
    if branch_id:
        sql += " AND e.branch_id = ?"
        params.append(branch_id)
    if department_id:
        sql += " AND e.department_id = ?"
        params.append(department_id)
    sql += " ORDER BY e.full_name"
    employees = [dict(r) for r in query(sql, params)]

    stats = []
    for employee in employees:
        row = {
            "employee": employee, "present_days": 0, "late_days": 0, "absent_days": 0,
            "leave_days": 0, "worked_minutes": 0, "late_minutes": 0, "early_minutes": 0,
            "overtime_minutes": 0, "short_minutes": 0, "incomplete_days": 0,
        }
        cursor = start
        while cursor <= end:
            s = compute_summary(employee, cursor, persist=False)
            if s["status"] in {"present", "late", "incomplete"}:
                row["present_days"] += 1
                row["worked_minutes"] += s["worked_minutes"]
            if s["late_minutes"] > 0:
                row["late_days"] += 1
                row["late_minutes"] += s["late_minutes"]
            if s["status"] == "absent":
                row["absent_days"] += 1
            if s["status"] == "leave":
                row["leave_days"] += 1
            if s["status"] == "incomplete":
                row["incomplete_days"] += 1
            row["early_minutes"] += s["early_leave_minutes"]
            row["overtime_minutes"] += s["overtime_minutes"]
            row["short_minutes"] += s["short_minutes"]
            cursor += timedelta(days=1)
        overtime = query_one(
            """SELECT COALESCE(SUM(hours), 0) AS h FROM overtime_requests
               WHERE employee_id = ? AND status = 'approved' AND work_date BETWEEN ? AND ?""",
            (employee["id"], start.isoformat(), end.isoformat()),
        )
        row["approved_overtime_hours"] = overtime["h"] if overtime else 0
        stats.append(row)
    return stats


def list_missing_checkouts(user, d: date | None = None) -> list[dict]:
    d = d or today()
    employees = scoped_employees(user)
    result = []
    for employee in employees:
        s = compute_summary(employee, d, persist=False)
        if s["first_in"] and not s["last_out"]:
            item = dict(s)
            item["employee_name"] = employee["full_name"]
            item["employee_no"] = employee["employee_no"]
            item["branch_name"] = employee["branch_name"]
            result.append(item)
    return result
