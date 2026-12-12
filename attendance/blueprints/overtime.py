from __future__ import annotations

from datetime import timedelta

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from ..db import execute, insert, query, query_one
from ..permissions import login_required
from ..services import (
    approve_overtime, audit, get_visible_employee, notify_roles, scoped_employees,
)
from ..utils import combine, parse_date, safe_int, today

bp = Blueprint("overtime", __name__)


@bp.get("/overtime")
@login_required
def index():
    user = g.user
    status = request.args.get("status", "")
    sql = """SELECT ot.*, e.full_name, e.employee_no, b.name AS branch_name,
                    d.name AS department_name, u.full_name AS decided_by_name
             FROM overtime_requests ot
             JOIN employees e ON e.id = ot.employee_id
             LEFT JOIN branches b ON b.id = e.branch_id
             LEFT JOIN departments d ON d.id = e.department_id
             LEFT JOIN users u ON u.id = ot.decided_by
             WHERE ot.company_id = ?"""
    params: list = [user["company_id"]]
    if user["role"] == "employee":
        sql += " AND ot.employee_id = ?"
        params.append(user.get("employee_id") or 0)
    elif user["role"] == "manager":
        sql += " AND e.branch_id = ?"
        params.append(user["branch_id"])
        if user.get("department_id"):
            sql += " AND e.department_id = ?"
            params.append(user["department_id"])
    if status:
        sql += " AND ot.status = ?"
        params.append(status)
    sql += " ORDER BY CASE ot.status WHEN 'pending' THEN 0 ELSE 1 END, ot.work_date DESC, ot.id DESC LIMIT 300"
    requests = query(sql, params)
    return render_template(
        "overtime.html", requests=requests, status=status, employees=scoped_employees(user),
        page_title="العمل الإضافي",
    )


@bp.post("/overtime/new")
@login_required
def new():
    user = g.user
    employee_id = safe_int(request.form.get("employee_id")) if user["role"] in {"admin", "hr"} else (user.get("employee_id") or 0)
    employee = get_visible_employee(user, employee_id)
    d = parse_date(request.form.get("work_date"), today())
    start = request.form.get("start_time", "")
    end = request.form.get("end_time", "")
    reason = request.form.get("reason", "").strip()
    if not employee:
        flash("الموظف غير صالح.", "danger")
        return redirect(url_for("overtime.index"))
    if not start or not end:
        flash("وقت البداية والنهاية مطلوبان.", "danger")
        return redirect(url_for("overtime.index"))
    try:
        start_dt = combine(d, start)
        end_dt = combine(d, end)
    except (ValueError, TypeError):
        flash("أوقات العمل الإضافي غير صالحة.", "danger")
        return redirect(url_for("overtime.index"))
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)
    minutes = int((end_dt - start_dt).total_seconds() // 60)
    if minutes <= 0 or minutes > 12 * 60:
        flash("مدة العمل الإضافي يجب أن تكون بين دقيقة و12 ساعة.", "danger")
        return redirect(url_for("overtime.index"))
    if not reason:
        flash("سبب العمل الإضافي مطلوب.", "danger")
        return redirect(url_for("overtime.index"))
    request_id = insert(
        """INSERT INTO overtime_requests
           (company_id, employee_id, work_date, start_time, end_time, hours, reason, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')""",
        (user["company_id"], employee["id"], d.isoformat(), start, end,
         round(minutes / 60, 2), reason),
    )
    notify_roles(
        user["company_id"], ("hr", "admin"), "طلب عمل إضافي جديد",
        f"{employee['full_name']} طلب {round(minutes/60, 2)} ساعة إضافية بتاريخ {d.isoformat()}.",
        "warning", exclude_user_id=user["id"],
    )
    audit(user["company_id"], user, "overtime.create", "overtime_request", request_id,
          new={"employee": employee["full_name"], "date": d.isoformat(), "hours": round(minutes / 60, 2)})
    flash("تم إرسال طلب العمل الإضافي للاعتماد.", "success")
    return redirect(url_for("overtime.index"))


@bp.post("/overtime/<int:request_id>/decide")
@login_required
def decide(request_id: int):
    user = g.user
    if user["role"] not in {"admin", "hr", "manager"}:
        abort(403)
    action = request.form.get("action")
    if action not in {"approve", "reject"}:
        flash("إجراء غير صالح.", "danger")
        return redirect(url_for("overtime.index"))
    ok, message = approve_overtime(
        request_id, user, action == "approve", request.form.get("note", "").strip()
    )
    flash(message, "success" if ok else "danger")
    return redirect(url_for("overtime.index", status="pending"))


@bp.post("/overtime/<int:request_id>/cancel")
@login_required
def cancel(request_id: int):
    user = g.user
    req = query_one(
        "SELECT * FROM overtime_requests WHERE id = ? AND company_id = ?",
        (request_id, user["company_id"]),
    )
    if not req:
        abort(404)
    if user["role"] == "employee" and req["employee_id"] != user.get("employee_id"):
        abort(403)
    if req["status"] != "pending":
        flash("لا يمكن إلغاء طلب تم البت فيه.", "warning")
        return redirect(url_for("overtime.index"))
    execute("UPDATE overtime_requests SET status = 'cancelled' WHERE id = ?", (request_id,))
    audit(user["company_id"], user, "overtime.cancel", "overtime_request", request_id,
          old={"status": "pending"}, new={"status": "cancelled"})
    flash("تم إلغاء طلب العمل الإضافي.", "info")
    return redirect(url_for("overtime.index"))
