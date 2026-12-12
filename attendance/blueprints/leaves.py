from __future__ import annotations

from datetime import date, timedelta

from flask import (
    Blueprint, abort, flash, g, redirect, render_template, request, url_for,
)

from ..db import execute, insert, query, query_one
from ..permissions import login_required, roles_required
from ..services import (
    approve_leave, audit, can_access_employee, get_visible_employee, leave_balance_summary,
    leave_days_count, notify_employee, notify_roles, recalc_leave_used, scoped_employees,
)
from ..utils import fmt_date, month_bounds, parse_date, safe_float, safe_int, today

bp = Blueprint("leaves", __name__)


def _status_filter() -> str:
    return request.args.get("status", "")


@bp.get("/leaves")
@login_required
def index():
    user = g.user
    status = _status_filter()
    sql = """SELECT lr.*, lt.name AS leave_type_name, lt.paid, e.full_name, e.employee_no,
                    b.name AS branch_name, d.name AS department_name, u.full_name AS decided_by_name
             FROM leave_requests lr
             JOIN leave_types lt ON lt.id = lr.leave_type_id
             JOIN employees e ON e.id = lr.employee_id
             LEFT JOIN branches b ON b.id = e.branch_id
             LEFT JOIN departments d ON d.id = e.department_id
             LEFT JOIN users u ON u.id = lr.decided_by
             WHERE lr.company_id = ?"""
    params: list = [user["company_id"]]
    if user["role"] == "employee":
        sql += " AND lr.employee_id = ?"
        params.append(user.get("employee_id") or 0)
    elif user["role"] == "manager":
        sql += " AND e.branch_id = ?"
        params.append(user["branch_id"])
        if user.get("department_id"):
            sql += " AND e.department_id = ?"
            params.append(user["department_id"])
    if status:
        sql += " AND lr.status = ?"
        params.append(status)
    sql += " ORDER BY CASE lr.status WHEN 'pending' THEN 0 ELSE 1 END, lr.created_at DESC LIMIT 300"
    requests = query(sql, params)

    balances = []
    if user.get("employee_id"):
        employee = query_one("SELECT * FROM employees WHERE id = ?", (user["employee_id"],))
        if employee:
            balances = leave_balance_summary(dict(employee))
    types = query(
        "SELECT * FROM leave_types WHERE company_id = ? AND active = 1 ORDER BY name",
        (user["company_id"],),
    )

    # تقويم إجازات الفريق للشهر الحالي
    start, end = month_bounds()
    calendar = {}
    cal_sql = """SELECT lr.*, e.full_name, lt.name AS leave_type_name
                 FROM leave_requests lr
                 JOIN employees e ON e.id = lr.employee_id
                 JOIN leave_types lt ON lt.id = lr.leave_type_id
                 WHERE lr.status = 'approved' AND lr.start_date <= ? AND lr.end_date >= ?"""
    cal_params: list = [end.isoformat(), start.isoformat()]
    if user["role"] == "employee":
        cal_sql += " AND lr.employee_id = ?"
        cal_params.append(user.get("employee_id") or 0)
    elif user["role"] == "manager":
        cal_sql += " AND e.branch_id = ?"
        cal_params.append(user["branch_id"])
        if user.get("department_id"):
            cal_sql += " AND e.department_id = ?"
            cal_params.append(user["department_id"])
    for row in query(cal_sql, cal_params):
        cursor = max(parse_date(row["start_date"]), start)
        last = min(parse_date(row["end_date"]), end)
        while cursor <= last:
            calendar.setdefault(cursor.isoformat(), []).append(dict(row))
            cursor += timedelta(days=1)

    return render_template(
        "leaves.html", requests=requests, balances=balances, types=types, status=status,
        employees=scoped_employees(user) if user["role"] in {"admin", "hr"} else [],
        calendar=calendar, month_start=start, month_end=end,
        page_title="الإجازات والأرصدة",
    )


@bp.route("/leaves/new", methods=["GET", "POST"])
@login_required
def new():
    user = g.user
    employees = scoped_employees(user) if user["role"] in {"admin", "hr"} else []
    types = query(
        "SELECT * FROM leave_types WHERE company_id = ? AND active = 1 ORDER BY name",
        (user["company_id"],),
    )
    if request.method == "POST":
        form = request.form
        employee_id = safe_int(form.get("employee_id")) if user["role"] in {"admin", "hr"} else (user.get("employee_id") or 0)
        employee = get_visible_employee(user, employee_id)
        leave_type = query_one(
            "SELECT * FROM leave_types WHERE id = ? AND company_id = ? AND active = 1",
            (safe_int(form.get("leave_type_id")), user["company_id"]),
        )
        start = parse_date(form.get("start_date"))
        end = parse_date(form.get("end_date"))
        reason = form.get("reason", "").strip()
        document = form.get("document_name", "").strip()
        errors = []
        if not employee:
            errors.append("الموظف غير صالح.")
        if not leave_type:
            errors.append("نوع الإجازة غير صالح.")
        if not start or not end or end < start:
            errors.append("تاريخ البداية والنهاية مطلوبان ويجب أن تكون النهاية بعد البداية.")
        if start and start < today() - timedelta(days=30):
            errors.append("لا يمكن تقديم طلب بأثر رجعي يتجاوز 30 يوماً.")
        if leave_type and leave_type["requires_document"] and not document:
            errors.append("هذا النوع من الإجازات يتطلب إرفاق مستند (اكتب اسم المستند على الأقل).")
        days = 0
        if employee and start and end and end >= start and leave_type:
            days = leave_days_count(employee, start, end)
            if days == 0:
                errors.append("الفترة المحددة لا تتضمن أي يوم عمل.")
            bal = query_one(
                "SELECT * FROM leave_balances WHERE employee_id = ? AND leave_type_id = ? AND year = ?",
                (employee["id"], leave_type["id"], start.year),
            )
            if not bal:
                insert(
                    """INSERT INTO leave_balances
                       (company_id, employee_id, leave_type_id, year, entitled_days, used_days, adjustment_days)
                       VALUES (?, ?, ?, ?, ?, 0, 0)""",
                    (user["company_id"], employee["id"], leave_type["id"], start.year,
                     leave_type["annual_quota_days"]),
                )
                bal = query_one(
                    "SELECT * FROM leave_balances WHERE employee_id = ? AND leave_type_id = ? AND year = ?",
                    (employee["id"], leave_type["id"], start.year),
                )
            remaining = bal["entitled_days"] + bal["adjustment_days"] - bal["used_days"]
            if leave_type["annual_quota_days"] > 0 and days > remaining:
                errors.append(f"الرصيد غير كافٍ. المتبقي {remaining} يوم والمطلوب {days} يوم.")
        if errors:
            for error in errors:
                flash(error, "danger")
            return render_template("leave_form.html", employees=employees, types=types,
                                   form=form, page_title="طلب إجازة"), 400
        request_id = insert(
            """INSERT INTO leave_requests
               (company_id, employee_id, leave_type_id, start_date, end_date, days, reason,
                document_name, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
            (user["company_id"], employee["id"], leave_type["id"], start.isoformat(),
             end.isoformat(), days, reason, document or None),
        )
        notify_roles(
            user["company_id"], ("hr", "admin"), "طلب إجازة جديد بانتظار الاعتماد",
            f"{employee['full_name']} طلب {days} يوم عمل من {start.isoformat()} إلى {end.isoformat()}.",
            "warning", exclude_user_id=user["id"],
        )
        audit(user["company_id"], user, "leave.create", "leave_request", request_id,
              new={"employee": employee["full_name"], "days": days, "from": start.isoformat(),
                   "to": end.isoformat()})
        flash("تم إرسال طلب الإجازة للاعتماد.", "success")
        return redirect(url_for("leaves.index"))

    return render_template("leave_form.html", employees=employees, types=types, form={},
                           page_title="طلب إجازة")


@bp.post("/leaves/<int:request_id>/decide")
@login_required
def decide(request_id: int):
    user = g.user
    if user["role"] not in {"admin", "hr", "manager"}:
        abort(403)
    action = request.form.get("action")
    if action not in {"approve", "reject"}:
        flash("إجراء غير صالح.", "danger")
        return redirect(url_for("leaves.index"))
    note = request.form.get("note", "").strip()
    ok, message = approve_leave(request_id, user, action == "approve", note)
    flash(message, "success" if ok else "danger")
    return redirect(url_for("leaves.index", status="pending"))


@bp.post("/leaves/<int:request_id>/cancel")
@login_required
def cancel(request_id: int):
    user = g.user
    req = query_one(
        "SELECT * FROM leave_requests WHERE id = ? AND company_id = ?",
        (request_id, user["company_id"]),
    )
    if not req:
        abort(404)
    if user["role"] == "employee" and req["employee_id"] != user.get("employee_id"):
        abort(403)
    if req["status"] != "pending":
        flash("لا يمكن إلغاء طلب تم البت فيه.", "warning")
        return redirect(url_for("leaves.index"))
    execute("UPDATE leave_requests SET status = 'cancelled' WHERE id = ?", (request_id,))
    audit(user["company_id"], user, "leave.cancel", "leave_request", request_id,
          old={"status": "pending"}, new={"status": "cancelled"})
    flash("تم إلغاء طلب الإجازة.", "info")
    return redirect(url_for("leaves.index"))


@bp.post("/leaves/types")
@login_required
@roles_required("admin", "hr")
def create_type():
    user = g.user
    name = request.form.get("name", "").strip()
    if not name:
        flash("اسم نوع الإجازة مطلوب.", "danger")
        return redirect(url_for("leaves.index"))
    type_id = insert(
        """INSERT INTO leave_types (company_id, name, annual_quota_days, requires_document, paid, active)
           VALUES (?, ?, ?, ?, ?, 1)""",
        (user["company_id"], name, safe_float(request.form.get("annual_quota_days"), 0),
         1 if request.form.get("requires_document") == "1" else 0,
         1 if request.form.get("paid", "1") == "1" else 0),
    )
    audit(user["company_id"], user, "leave_type.create", "leave_type", type_id, new={"name": name})
    flash("تمت إضافة نوع الإجازة.", "success")
    return redirect(url_for("leaves.index"))


@bp.post("/leaves/types/<int:type_id>/update")
@login_required
@roles_required("admin", "hr")
def update_type(type_id: int):
    user = g.user
    lt = query_one(
        "SELECT * FROM leave_types WHERE id = ? AND company_id = ?",
        (type_id, user["company_id"]),
    )
    if not lt:
        abort(404)
    execute(
        """UPDATE leave_types SET name = ?, annual_quota_days = ?, requires_document = ?, paid = ?, active = ?
           WHERE id = ?""",
        (
            request.form.get("name", lt["name"]).strip() or lt["name"],
            safe_float(request.form.get("annual_quota_days"), lt["annual_quota_days"]),
            1 if request.form.get("requires_document") == "1" else 0,
            1 if request.form.get("paid", "1") == "1" else 0,
            0 if request.form.get("active") == "0" else 1,
            type_id,
        ),
    )
    audit(user["company_id"], user, "leave_type.update", "leave_type", type_id,
          old={"name": lt["name"]}, new={"name": request.form.get("name")})
    flash("تم تحديث نوع الإجازة.", "success")
    return redirect(url_for("leaves.index"))


@bp.post("/leaves/balances/adjust")
@login_required
@roles_required("admin", "hr")
def adjust_balance():
    user = g.user
    employee = get_visible_employee(user, safe_int(request.form.get("employee_id")))
    leave_type = query_one(
        "SELECT * FROM leave_types WHERE id = ? AND company_id = ?",
        (safe_int(request.form.get("leave_type_id")), user["company_id"]),
    )
    year = safe_int(request.form.get("year"), today().year)
    if not employee or not leave_type:
        flash("بيانات الرصيد غير صالحة.", "danger")
        return redirect(url_for("leaves.index"))
    row = query_one(
        "SELECT * FROM leave_balances WHERE employee_id = ? AND leave_type_id = ? AND year = ?",
        (employee["id"], leave_type["id"], year),
    )
    entitled = safe_float(request.form.get("entitled_days"), leave_type["annual_quota_days"])
    adjustment = safe_float(request.form.get("adjustment_days"), 0)
    if row:
        execute(
            "UPDATE leave_balances SET entitled_days = ?, adjustment_days = ? WHERE id = ?",
            (entitled, adjustment, row["id"]),
        )
    else:
        insert(
            """INSERT INTO leave_balances
               (company_id, employee_id, leave_type_id, year, entitled_days, used_days, adjustment_days)
               VALUES (?, ?, ?, ?, ?, 0, ?)""",
            (user["company_id"], employee["id"], leave_type["id"], year, entitled, adjustment),
        )
    recalc_leave_used(employee["id"], leave_type["id"], year)
    audit(user["company_id"], user, "leave_balance.adjust", "leave_balance", employee["id"],
          old={"entitled": row["entitled_days"] if row else 0},
          new={"entitled": entitled, "adjustment": adjustment, "year": year,
               "leave_type": leave_type["name"]})
    flash("تم تحديث رصيد الإجازة.", "success")
    return redirect(url_for("leaves.index"))
