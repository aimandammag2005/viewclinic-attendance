from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import date, timedelta

from flask import (
    Blueprint, abort, flash, g, redirect, render_template, request, send_file, url_for,
)

from ..db import execute, insert, query, query_one
from ..permissions import has_perm, login_required
from ..services import (
    audit, get_visible_employee, leave_balance_summary, monthly_employee_stats,
    scoped_employees, summaries_for_period,
)
from ..utils import (
    month_bounds, parse_date, safe_int, today,
)

bp = Blueprint("reports", __name__)

REPORT_LABELS = {
    "monthly": "تقرير الحضور الشهري",
    "daily": "سجل الحضور التفصيلي",
    "leaves": "تقرير الإجازات والأرصدة",
    "overtime": "تقرير العمل الإضافي",
    "corrections": "تقرير التصحيحات والاستثناءات",
    "payroll": "ملخص الدوام لدعم الرواتب",
    "audit": "سجل التدقيق",
}


def _filters(user):
    start = parse_date(request.args.get("from"))
    end = parse_date(request.args.get("to"))
    if not start or not end:
        default_start, default_end = month_bounds()
        start = start or default_start
        end = end or default_end
    if end < start:
        start, end = end, start
    if (end - start).days > 366:
        start = end - timedelta(days=366)
    report_type = request.args.get("type", "monthly")
    if report_type not in REPORT_LABELS:
        report_type = "monthly"
    if report_type == "audit" and not has_perm(user, "audit.read"):
        abort(403)
    branch_id = safe_int(request.args.get("branch")) or None
    department_id = safe_int(request.args.get("department")) or None
    employee_id = safe_int(request.args.get("employee")) or None
    q = request.args.get("q", "").strip()
    if employee_id and not get_visible_employee(user, employee_id):
        abort(403)
    branches = query("SELECT * FROM branches WHERE company_id = ? ORDER BY name", (user["company_id"],))
    departments = query(
        "SELECT * FROM departments WHERE company_id = ? ORDER BY name", (user["company_id"],)
    )
    employees = scoped_employees(user)
    selected_employee = None
    if employee_id:
        selected_employee = get_visible_employee(user, employee_id)
    return {
        "start": start, "end": end, "type": report_type, "branch_id": branch_id,
        "department_id": department_id, "employee_id": employee_id, "q": q,
        "branches": branches, "departments": departments, "all_employees": employees,
        "selected_employee": selected_employee,
    }


def _apply_employee_filters(employees, f):
    result = employees
    if f["employee_id"]:
        result = [e for e in result if e["id"] == f["employee_id"]]
    if f["q"]:
        needle = f["q"].lower()
        result = [e for e in result if needle in e["full_name"].lower()
                  or needle in (e["employee_no"] or "").lower()]
    return result


def _build(user, f):
    report_type = f["type"]
    start, end = f["start"], f["end"]
    employees = _apply_employee_filters(f["all_employees"], f)
    employee_ids = [e["id"] for e in employees]
    context = {"f": f, "report_labels": REPORT_LABELS, "employee_ids": employee_ids}

    if report_type == "monthly":
        stats = monthly_employee_stats(user, start, end, f["branch_id"], f["department_id"])
        if f["employee_id"]:
            stats = [s for s in stats if s["employee"]["id"] == f["employee_id"]]
        if f["q"]:
            needle = f["q"].lower()
            stats = [s for s in stats if needle in s["employee"]["full_name"].lower()
                     or needle in (s["employee"]["employee_no"] or "").lower()]
        totals = {key: 0 for key in (
            "present_days", "late_days", "absent_days", "leave_days",
            "worked_minutes", "late_minutes", "early_minutes", "overtime_minutes",
            "short_minutes", "incomplete_days", "approved_overtime_hours",
        )}
        for s in stats:
            for key in totals:
                totals[key] += s[key]
        context.update({"stats": stats, "totals": totals})

    elif report_type == "daily":
        rows = summaries_for_period(
            user, start, end, employee_id=f["employee_id"],
            branch_id=f["branch_id"], department_id=f["department_id"], persist=False,
        )
        if f["q"]:
            needle = f["q"].lower()
            rows = [r for r in rows if needle in r["employee_name"].lower()
                    or needle in (r["employee_no"] or "").lower()]
        counts = defaultdict(int)
        totals = {"worked": 0, "late": 0, "overtime": 0}
        by_date = {}
        for r in rows:
            counts[r["status"]] += 1
            totals["worked"] += r["worked_minutes"]
            totals["late"] += r["late_minutes"]
            totals["overtime"] += r["overtime_minutes"]
            day = by_date.setdefault(r["work_date"], {"present": 0, "absent": 0, "late": 0, "leave": 0})
            if r["status"] in {"present", "late", "incomplete"}:
                day["present"] += 1
            if r["status"] == "absent":
                day["absent"] += 1
            if r["late_minutes"] > 0:
                day["late"] += 1
            if r["status"] == "leave":
                day["leave"] += 1
        context.update({"rows": rows[:1000], "counts": dict(counts), "totals": dict(totals),
                        "by_date": [{"date": d, **v} for d, v in sorted(by_date.items())]})

    elif report_type == "leaves":
        if employee_ids:
            placeholders = ",".join("?" for _ in employee_ids)
            rows = [dict(r) for r in query(
                f"""SELECT lr.*, lt.name AS leave_type_name, e.full_name, e.employee_no,
                           b.name AS branch_name, d.name AS department_name
                    FROM leave_requests lr
                    JOIN leave_types lt ON lt.id = lr.leave_type_id
                    JOIN employees e ON e.id = lr.employee_id
                    LEFT JOIN branches b ON b.id = e.branch_id
                    LEFT JOIN departments d ON d.id = e.department_id
                    WHERE lr.company_id = ? AND lr.start_date <= ? AND lr.end_date >= ?
                      AND lr.employee_id IN ({placeholders})
                    ORDER BY lr.start_date DESC""",
                (user["company_id"], end.isoformat(), start.isoformat(), *employee_ids),
            )]
        else:
            rows = []
        year = start.year
        balances = []
        for employee in employees:
            for bal in leave_balance_summary(employee, year):
                balances.append({"employee": employee, "balance": bal})
        totals = {
            "approved": sum(r["days"] for r in rows if r["status"] == "approved"),
            "pending": sum(r["days"] for r in rows if r["status"] == "pending"),
            "rejected": sum(r["days"] for r in rows if r["status"] == "rejected"),
        }
        context.update({"rows": rows, "balances": balances, "totals": totals})

    elif report_type == "overtime":
        if employee_ids:
            placeholders = ",".join("?" for _ in employee_ids)
            rows = [dict(r) for r in query(
                f"""SELECT ot.*, e.full_name, e.employee_no, b.name AS branch_name,
                           d.name AS department_name, u.full_name AS decided_by_name
                    FROM overtime_requests ot
                    JOIN employees e ON e.id = ot.employee_id
                    LEFT JOIN branches b ON b.id = e.branch_id
                    LEFT JOIN departments d ON d.id = e.department_id
                    LEFT JOIN users u ON u.id = ot.decided_by
                    WHERE ot.company_id = ? AND ot.work_date BETWEEN ? AND ?
                      AND ot.employee_id IN ({placeholders})
                    ORDER BY ot.work_date DESC""",
                (user["company_id"], start.isoformat(), end.isoformat(), *employee_ids),
            )]
        else:
            rows = []
        totals = {
            "approved_hours": sum(r["hours"] for r in rows if r["status"] == "approved"),
            "pending_hours": sum(r["hours"] for r in rows if r["status"] == "pending"),
            "requests": len(rows),
        }
        context.update({"rows": rows, "totals": totals})

    elif report_type == "corrections":
        if employee_ids:
            placeholders = ",".join("?" for _ in employee_ids)
            rows = [dict(r) for r in query(
                f"""SELECT cr.*, e.full_name, e.employee_no, b.name AS branch_name,
                           d.name AS department_name, u.full_name AS decided_by_name
                    FROM correction_requests cr
                    JOIN employees e ON e.id = cr.employee_id
                    LEFT JOIN branches b ON b.id = e.branch_id
                    LEFT JOIN departments d ON d.id = e.department_id
                    LEFT JOIN users u ON u.id = cr.decided_by
                    WHERE cr.company_id = ? AND cr.work_date BETWEEN ? AND ?
                      AND cr.employee_id IN ({placeholders})
                    ORDER BY cr.work_date DESC""",
                (user["company_id"], start.isoformat(), end.isoformat(), *employee_ids),
            )]
        else:
            rows = []
        totals = {"requests": len(rows),
                  "approved": len([r for r in rows if r["status"] == "approved"]),
                  "pending": len([r for r in rows if r["status"] == "pending"]),
                  "rejected": len([r for r in rows if r["status"] == "rejected"])}
        context.update({"rows": rows, "totals": totals})

    elif report_type == "payroll":
        stats = monthly_employee_stats(user, start, end, f["branch_id"], f["department_id"])
        if f["employee_id"]:
            stats = [s for s in stats if s["employee"]["id"] == f["employee_id"]]
        if f["q"]:
            needle = f["q"].lower()
            stats = [s for s in stats if needle in s["employee"]["full_name"].lower()
                     or needle in (s["employee"]["employee_no"] or "").lower()]
        rows = []
        for s in stats:
            rows.append({
                "employee": s["employee"],
                "worked_hours": round(s["worked_minutes"] / 60, 2),
                "present_days": s["present_days"],
                "absent_days": s["absent_days"],
                "late_minutes": s["late_minutes"],
                "early_minutes": s["early_minutes"],
                "approved_overtime_hours": s["approved_overtime_hours"],
                "leave_days": s["leave_days"],
                "short_minutes": s["short_minutes"],
            })
        totals = {
            "worked_hours": round(sum(r["worked_hours"] for r in rows), 2),
            "approved_overtime_hours": round(sum(r["approved_overtime_hours"] for r in rows), 2),
            "late_minutes": sum(r["late_minutes"] for r in rows),
            "absent_days": sum(r["absent_days"] for r in rows),
            "leave_days": sum(r["leave_days"] for r in rows),
        }
        context.update({"rows": rows, "totals": totals})

    elif report_type == "audit":
        sql = """SELECT a.*, c.name AS company_name FROM audit_logs a
                 LEFT JOIN companies c ON c.id = a.company_id
                 WHERE a.company_id = ? AND substr(a.created_at,1,10) BETWEEN ? AND ?"""
        params: list = [user["company_id"], start.isoformat(), end.isoformat()]
        action = request.args.get("action", "").strip()
        if action:
            sql += " AND a.action LIKE ?"
            params.append(f"%{action}%")
        if f["q"]:
            sql += " AND (a.username LIKE ? OR a.entity LIKE ? OR a.action LIKE ? OR a.new_value LIKE ?)"
            params.extend([f"%{f['q']}%"] * 4)
        sql += " ORDER BY a.created_at DESC, a.id DESC LIMIT 1000"
        rows = [dict(r) for r in query(sql, params)]
        context.update({"rows": rows, "action": action})

    return context


@bp.get("/reports")
@login_required
def index():
    user = g.user
    if user["role"] == "employee":
        abort(403)
    f = _filters(user)
    context = _build(user, f)
    return render_template("reports.html", **context, page_title="التقارير")


def _csv_response(filename: str, header: list, rows: list):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    data = io.BytesIO(("\ufeff" + output.getvalue()).encode("utf-8"))
    data.seek(0)
    return send_file(data, mimetype="text/csv; charset=utf-8", as_attachment=True,
                     download_name=filename)


@bp.get("/reports/export.csv")
@login_required
def export_csv():
    user = g.user
    if user["role"] == "employee":
        abort(403)
    f = _filters(user)
    context = _build(user, f)
    start, end = f["start"], f["end"]
    report_type = f["type"]

    if report_type == "monthly":
        rows = [[
            s["employee"]["employee_no"], s["employee"]["full_name"],
            s["employee"]["branch_name"] or "", s["employee"]["department_name"] or "",
            s["present_days"], s["late_days"], s["absent_days"], s["leave_days"],
            round(s["worked_minutes"] / 60, 2), s["late_minutes"], s["early_minutes"],
            round(s["overtime_minutes"] / 60, 2), round(s["short_minutes"] / 60, 2),
            s["approved_overtime_hours"],
        ] for s in context["stats"]]
        header = ["رقم الموظف", "الموظف", "الفرع", "القسم", "أيام الحضور", "أيام التأخير",
                  "أيام الغياب", "أيام الإجازة", "ساعات العمل", "دقائق التأخير",
                  "دقائق الانصراف المبكر", "ساعات إضافية محسوبة", "ساعات ناقصة",
                  "ساعات إضافية معتمدة"]
        filename = f"monthly-{start}-{end}.csv"
    elif report_type == "daily":
        rows = [[
            r["work_date"], r["employee_no"], r["employee_name"], r["branch_name"] or "",
            r["department_name"] or "", r["status"], r["first_in"] or "", r["last_out"] or "",
            round(r["worked_minutes"] / 60, 2), r["late_minutes"], r["early_leave_minutes"],
            r["overtime_minutes"], r["note"],
        ] for r in context["rows"]]
        header = ["التاريخ", "رقم الموظف", "الموظف", "الفرع", "القسم", "الحالة",
                  "أول حضور", "آخر انصراف", "ساعات العمل", "دقائق التأخير",
                  "دقائق الانصراف المبكر", "دقائق إضافية", "ملاحظات"]
        filename = f"daily-{start}-{end}.csv"
    elif report_type == "leaves":
        rows = [[
            r["employee_no"], r["full_name"], r["leave_type_name"], r["start_date"],
            r["end_date"], r["days"], r["status"], r["decided_by_name"] or "", r["decision_note"] or "",
        ] for r in context["rows"]]
        header = ["رقم الموظف", "الموظف", "نوع الإجازة", "من", "إلى", "الأيام", "الحالة",
                  "المعتمد", "ملاحظة القرار"]
        filename = f"leaves-{start}-{end}.csv"
    elif report_type == "overtime":
        rows = [[
            r["employee_no"], r["full_name"], r["work_date"], r["start_time"], r["end_time"],
            r["hours"], r["status"], r["reason"] or "", r["decided_by_name"] or "",
        ] for r in context["rows"]]
        header = ["رقم الموظف", "الموظف", "التاريخ", "من", "إلى", "الساعات", "الحالة",
                  "السبب", "المعتمد"]
        filename = f"overtime-{start}-{end}.csv"
    elif report_type == "corrections":
        rows = [[
            r["employee_no"], r["full_name"], r["work_date"], r["request_type"], r["proposed_in"] or "",
            r["proposed_out"] or "", r["reason"], r["status"], r["decided_by_name"] or "",
            r["decision_note"] or "",
        ] for r in context["rows"]]
        header = ["رقم الموظف", "الموظف", "التاريخ", "نوع الطلب", "حضور مقترح",
                  "انصراف مقترح", "السبب", "الحالة", "المعتمد", "ملاحظة القرار"]
        filename = f"corrections-{start}-{end}.csv"
    elif report_type == "payroll":
        rows = [[
            r["employee"]["employee_no"], r["employee"]["full_name"],
            r["employee"]["branch_name"] or "", r["worked_hours"], r["present_days"],
            r["absent_days"], r["late_minutes"], r["early_minutes"],
            r["approved_overtime_hours"], r["leave_days"], r["short_minutes"],
        ] for r in context["rows"]]
        header = ["رقم الموظف", "الموظف", "الفرع", "ساعات العمل", "أيام الحضور",
                  "أيام الغياب", "دقائق التأخير", "دقائق الانصراف المبكر",
                  "ساعات إضافية معتمدة", "أيام الإجازة", "دقائق نقص"]
        filename = f"payroll-{start}-{end}.csv"
        insert(
            """INSERT INTO payroll_exports
               (company_id, period_start, period_end, generated_by, rows_count, total_hours)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user["company_id"], start.isoformat(), end.isoformat(), user["id"], len(rows),
             context["totals"]["worked_hours"]),
        )
        audit(user["company_id"], user, "payroll.export", "payroll_export", None,
              new={"from": start.isoformat(), "to": end.isoformat(), "rows": len(rows)})
    elif report_type == "audit":
        rows = [[
            r["created_at"], r["username"], r["action"], r["entity"], r["entity_id"] or "",
            (r["old_value"] or "")[:300], (r["new_value"] or "")[:300], r["ip"] or "",
        ] for r in context["rows"]]
        header = ["الوقت", "المستخدم", "الإجراء", "الكيان", "المعرف", "القيمة السابقة",
                  "القيمة الجديدة", "IP"]
        filename = f"audit-{start}-{end}.csv"
    else:
        abort(400)

    audit(user["company_id"], user, "report.export", "report", report_type,
          new={"from": start.isoformat(), "to": end.isoformat(), "rows": len(rows)})
    return _csv_response(filename, header, rows)


@bp.post("/reports/payroll/export")
@login_required
def payroll_export():
    if g.user["role"] not in {"admin", "hr", "auditor"}:
        abort(403)
    args = request.form.to_dict()
    query_string = "&".join(f"{k}={v}" for k, v in args.items() if k in {"from", "to", "branch", "department", "employee", "q"})
    return redirect(url_for("reports.export_csv", type="payroll", **{k: v for k, v in args.items() if k in {"from", "to", "branch", "department", "employee", "q"}}))
