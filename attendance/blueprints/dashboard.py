from __future__ import annotations

from datetime import date

from flask import Blueprint, g, render_template

from ..permissions import login_required
from ..services import dashboard_data, leave_balance_summary, monthly_employee_stats, scoped_employees, summary_for
from ..utils import month_bounds, parse_date, today
from ..db import query, query_one

bp = Blueprint("dashboard", __name__)


@bp.get("/")
@login_required
def index():
    user = g.user
    data = dashboard_data(user)
    personal = None
    if user["role"] == "employee" and user.get("employee_id"):
        employee = query_one("SELECT * FROM employees WHERE id = ?", (user["employee_id"],))
        if employee:
            employee = dict(employee)
            month_start, month_end = month_bounds()
            stats = monthly_employee_stats(user, month_start, month_end)[0]
            balances = leave_balance_summary(employee)
            own_requests = {
                "leaves": query(
                    "SELECT * FROM leave_requests WHERE employee_id = ? ORDER BY created_at DESC LIMIT 4",
                    (employee["id"],),
                ),
                "corrections": query(
                    "SELECT * FROM correction_requests WHERE employee_id = ? ORDER BY created_at DESC LIMIT 4",
                    (employee["id"],),
                ),
                "overtime": query(
                    "SELECT * FROM overtime_requests WHERE employee_id = ? ORDER BY created_at DESC LIMIT 4",
                    (employee["id"],),
                ),
            }
            personal = {
                "employee": employee,
                "today": summary_for(employee, today(), persist=True),
                "stats": stats,
                "balances": balances,
                "requests": own_requests,
                "month_start": month_start,
                "month_end": month_end,
            }
    return render_template("dashboard.html", data=data, personal=personal, page_title="لوحة التحكم")
