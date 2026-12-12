from __future__ import annotations

from datetime import timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from ..db import execute, insert, query, query_one
from ..permissions import login_required, roles_required
from ..services import audit, scoped_employees
from ..utils import is_workday, parse_date, safe_int, today

bp = Blueprint("schedules", __name__)


def _validate_times(start: str, end: str) -> bool:
    for value in (start, end):
        try:
            hour, minute = value.split(":")
            if not (0 <= int(hour) <= 23 and 0 <= int(minute) <= 59):
                return False
        except (ValueError, AttributeError):
            return False
    return True


@bp.get("/schedules")
@login_required
def index():
    user = g.user
    if user["role"] not in {"admin", "hr", "auditor"}:
        abort(403)
    schedules = [dict(r) for r in query(
        "SELECT * FROM work_schedules WHERE company_id = ? ORDER BY active DESC, name",
        (user["company_id"],),
    )]
    assignment_rows = query(
        """SELECT a.*, s.name AS schedule_name, e.full_name, e.employee_no, e.id AS emp_id
           FROM employee_shift_assignments a
           JOIN work_schedules s ON s.id = a.schedule_id
           JOIN employees e ON e.id = a.employee_id
           WHERE a.company_id = ? AND (a.effective_to IS NULL OR a.effective_to >= ?)
           ORDER BY s.name, e.full_name""",
        (user["company_id"], today().isoformat()),
    )
    assignments = {}
    for row in assignment_rows:
        assignments.setdefault(row["schedule_name"], []).append(dict(row))
    employees = scoped_employees(user)
    return render_template(
        "schedules.html", schedules=schedules, assignments=assignments,
        employees=employees, page_title="الجداول والورديات",
    )


@bp.post("/schedules/new")
@login_required
@roles_required("admin", "hr")
def create():
    user = g.user
    form = request.form
    name = form.get("name", "").strip()
    start, end = form.get("start_time", ""), form.get("end_time", "")
    if not name or not _validate_times(start, end):
        flash("اسم الوردية وأوقات صحيحة مطلوبة.", "danger")
        return redirect(url_for("schedules.index"))
    schedule_id = insert(
        """INSERT INTO work_schedules
           (company_id, name, start_time, end_time, grace_minutes, break_minutes,
            workdays, overtime_after_minutes, active)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)""",
        (
            user["company_id"], name, start, end,
            safe_int(form.get("grace_minutes"), 15), safe_int(form.get("break_minutes"), 60),
            ",".join(form.getlist("workdays")) or "7,1,2,3,4",
            safe_int(form.get("overtime_after_minutes"), 30),
        ),
    )
    audit(user["company_id"], user, "schedule.create", "work_schedule", schedule_id,
          new={"name": name, "start": start, "end": end})
    flash("تمت إضافة الوردية.", "success")
    return redirect(url_for("schedules.index"))


@bp.post("/schedules/<int:schedule_id>/update")
@login_required
@roles_required("admin", "hr")
def update(schedule_id: int):
    user = g.user
    sched = query_one(
        "SELECT * FROM work_schedules WHERE id = ? AND company_id = ?",
        (schedule_id, user["company_id"]),
    )
    if not sched:
        abort(404)
    form = request.form
    start, end = form.get("start_time", ""), form.get("end_time", "")
    if not _validate_times(start, end):
        flash("أوقات الوردية غير صالحة.", "danger")
        return redirect(url_for("schedules.index"))
    old = dict(sched)
    execute(
        """UPDATE work_schedules SET name = ?, start_time = ?, end_time = ?, grace_minutes = ?,
           break_minutes = ?, workdays = ?, overtime_after_minutes = ? WHERE id = ?""",
        (
            form.get("name", "").strip() or old["name"], start, end,
            safe_int(form.get("grace_minutes"), 15), safe_int(form.get("break_minutes"), 60),
            ",".join(form.getlist("workdays")) or old["workdays"],
            safe_int(form.get("overtime_after_minutes"), 30), schedule_id,
        ),
    )
    audit(user["company_id"], user, "schedule.update", "work_schedule", schedule_id,
          old={"name": old["name"], "start": old["start_time"], "end": old["end_time"]},
          new={"name": form.get("name"), "start": start, "end": end})
    flash("تم تحديث الوردية. أعد احتساب الملخصات إذا لزم الأمر.", "success")
    return redirect(url_for("schedules.index"))


@bp.post("/schedules/<int:schedule_id>/toggle")
@login_required
@roles_required("admin", "hr")
def toggle(schedule_id: int):
    user = g.user
    sched = query_one(
        "SELECT * FROM work_schedules WHERE id = ? AND company_id = ?",
        (schedule_id, user["company_id"]),
    )
    if not sched:
        abort(404)
    new_active = 0 if sched["active"] else 1
    execute("UPDATE work_schedules SET active = ? WHERE id = ?", (new_active, schedule_id))
    audit(user["company_id"], user, "schedule.toggle", "work_schedule", schedule_id,
          old={"active": sched["active"]}, new={"active": new_active})
    flash("تم تفعيل الوردية." if new_active else "تم تعطيل الوردية.", "success")
    return redirect(url_for("schedules.index"))


@bp.post("/schedules/assign")
@login_required
@roles_required("admin", "hr")
def assign():
    user = g.user
    schedule_id = safe_int(request.form.get("schedule_id"))
    employee_ids = [safe_int(x) for x in request.form.getlist("employee_ids") if safe_int(x)]
    effective_from = parse_date(request.form.get("effective_from"), today())
    schedule = query_one(
        "SELECT * FROM work_schedules WHERE id = ? AND company_id = ?",
        (schedule_id, user["company_id"]),
    )
    if not schedule or not employee_ids:
        flash("اختر وردية وموظفاً واحداً على الأقل.", "danger")
        return redirect(url_for("schedules.index"))
    gap_date = (effective_from - timedelta(days=1)).isoformat()
    count = 0
    for employee_id in employee_ids:
        employee = query_one(
            "SELECT * FROM employees WHERE id = ? AND company_id = ?",
            (employee_id, user["company_id"]),
        )
        if not employee:
            continue
        execute(
            """UPDATE employee_shift_assignments SET effective_to = ?
               WHERE employee_id = ? AND effective_to IS NULL AND effective_from <= ?""",
            (gap_date, employee_id, effective_from.isoformat()),
        )
        insert(
            """INSERT INTO employee_shift_assignments
               (company_id, employee_id, schedule_id, effective_from, created_by)
               VALUES (?, ?, ?, ?, ?)""",
            (user["company_id"], employee_id, schedule_id, effective_from.isoformat(), user["id"]),
        )
        count += 1
    audit(user["company_id"], user, "schedule.assign", "employee_shift_assignment", None,
          new={"schedule": schedule["name"], "employees": count, "from": effective_from.isoformat()})
    flash(f"تم تعيين الوردية لـ {count} موظفاً اعتباراً من {effective_from.isoformat()}.", "success")
    return redirect(url_for("schedules.index"))
