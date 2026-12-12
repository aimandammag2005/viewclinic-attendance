from __future__ import annotations

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from ..db import execute, insert, query, query_one
from ..permissions import login_required
from ..services import (
    approve_correction, audit, get_visible_employee, notify_roles, scoped_employees,
    summary_for,
)
from ..utils import parse_date, safe_int, today

bp = Blueprint("corrections", __name__)


@bp.get("/corrections")
@login_required
def index():
    user = g.user
    status = request.args.get("status", "")
    sql = """SELECT cr.*, e.full_name, e.employee_no, b.name AS branch_name,
                    d.name AS department_name, u.full_name AS decided_by_name
             FROM correction_requests cr
             JOIN employees e ON e.id = cr.employee_id
             LEFT JOIN branches b ON b.id = e.branch_id
             LEFT JOIN departments d ON d.id = e.department_id
             LEFT JOIN users u ON u.id = cr.decided_by
             WHERE cr.company_id = ?"""
    params: list = [user["company_id"]]
    if user["role"] == "employee":
        sql += " AND cr.employee_id = ?"
        params.append(user.get("employee_id") or 0)
    elif user["role"] == "manager":
        sql += " AND e.branch_id = ?"
        params.append(user["branch_id"])
        if user.get("department_id"):
            sql += " AND e.department_id = ?"
            params.append(user["department_id"])
    if status:
        sql += " AND cr.status = ?"
        params.append(status)
    sql += " ORDER BY CASE cr.status WHEN 'pending' THEN 0 ELSE 1 END, cr.created_at DESC LIMIT 300"
    requests = []
    for row in query(sql, params):
        item = dict(row)
        employee = query_one("SELECT * FROM employees WHERE id = ?", (row["employee_id"],))
        d = parse_date(row["work_date"])
        if employee and d:
            item["current"] = summary_for(dict(employee), d, persist=False)
        requests.append(item)
    return render_template(
        "corrections.html", requests=requests, status=status,
        employees=scoped_employees(user) if user["role"] in {"admin", "hr"} else [],
        page_title="طلبات التصحيح",
    )


@bp.route("/corrections/new", methods=["GET", "POST"])
@login_required
def new():
    user = g.user
    employees = scoped_employees(user) if user["role"] in {"admin", "hr"} else []
    if request.method == "POST":
        form = request.form
        employee_id = safe_int(form.get("employee_id")) if user["role"] in {"admin", "hr"} else (user.get("employee_id") or 0)
        employee = get_visible_employee(user, employee_id)
        d = parse_date(form.get("work_date"))
        request_type = form.get("request_type", "")
        proposed_in = form.get("proposed_in", "").strip()
        proposed_out = form.get("proposed_out", "").strip()
        reason = form.get("reason", "").strip()
        errors = []
        if not employee:
            errors.append("الموظف غير صالح.")
        if not d:
            errors.append("تاريخ اليوم المطلوب تصحيحه مطلوب.")
        elif d > today():
            errors.append("لا يمكن تصحيح يوم مستقبلي.")
        if request_type not in {"missing_in", "missing_out", "edit"}:
            errors.append("نوع التصحيح غير صالح.")
        if request_type == "missing_in" and not proposed_in:
            errors.append("وقت الحضور المقترح مطلوب.")
        if request_type == "missing_out" and not proposed_out:
            errors.append("وقت الانصراف المقترح مطلوب.")
        if request_type == "edit" and not (proposed_in or proposed_out):
            errors.append("أدخل وقت الحضور أو الانصراف المعدل.")
        if not reason:
            errors.append("سبب التصحيح مطلوب.")
        if employee and d and request_type in {"missing_in", "missing_out", "edit"}:
            existing = query_one(
                """SELECT id FROM correction_requests
                   WHERE employee_id = ? AND work_date = ? AND status = 'pending'""",
                (employee["id"], d.isoformat()),
            )
            if existing:
                errors.append("يوجد طلب تصحيح معلق لهذا اليوم بالفعل.")
        if errors:
            for error in errors:
                flash(error, "danger")
            return render_template("correction_form.html", employees=employees, form=form,
                                   page_title="طلب تصحيح"), 400
        request_id = insert(
            """INSERT INTO correction_requests
               (company_id, employee_id, work_date, request_type, proposed_in, proposed_out,
                reason, document_name, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
            (user["company_id"], employee["id"], d.isoformat(), request_type,
             proposed_in or None, proposed_out or None, reason,
             form.get("document_name", "").strip() or None),
        )
        notify_roles(
            user["company_id"], ("hr", "admin"), "طلب تصحيح سجل جديد",
            f"{employee['full_name']} قدّم طلب تصحيح ليوم {d.isoformat()}.", "warning",
            exclude_user_id=user["id"],
        )
        audit(user["company_id"], user, "correction.create", "correction_request", request_id,
              new={"employee": employee["full_name"], "date": d.isoformat(), "type": request_type})
        flash("تم إرسال طلب التصحيح للاعتماد.", "success")
        return redirect(url_for("corrections.index"))
    return render_template("correction_form.html", employees=employees, form={},
                           page_title="طلب تصحيح")


@bp.post("/corrections/<int:request_id>/decide")
@login_required
def decide(request_id: int):
    user = g.user
    if user["role"] not in {"admin", "hr", "manager"}:
        abort(403)
    action = request.form.get("action")
    if action not in {"approve", "reject"}:
        flash("إجراء غير صالح.", "danger")
        return redirect(url_for("corrections.index"))
    ok, message = approve_correction(
        request_id, user, action == "approve", request.form.get("note", "").strip()
    )
    flash(message, "success" if ok else "danger")
    return redirect(url_for("corrections.index", status="pending"))


@bp.post("/corrections/<int:request_id>/cancel")
@login_required
def cancel(request_id: int):
    user = g.user
    req = query_one(
        "SELECT * FROM correction_requests WHERE id = ? AND company_id = ?",
        (request_id, user["company_id"]),
    )
    if not req:
        abort(404)
    if user["role"] == "employee" and req["employee_id"] != user.get("employee_id"):
        abort(403)
    if req["status"] != "pending":
        flash("لا يمكن إلغاء طلب تم البت فيه.", "warning")
        return redirect(url_for("corrections.index"))
    execute("UPDATE correction_requests SET status = 'cancelled' WHERE id = ?", (request_id,))
    audit(user["company_id"], user, "correction.cancel", "correction_request", request_id,
          old={"status": "pending"}, new={"status": "cancelled"})
    flash("تم إلغاء طلب التصحيح.", "info")
    return redirect(url_for("corrections.index"))
