from __future__ import annotations

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from ..db import execute, query
from ..permissions import login_required
from ..services import audit
from ..utils import now_str

bp = Blueprint("notifications", __name__)


@bp.get("/notifications")
@login_required
def index():
    user = g.user
    rows = query(
        """SELECT * FROM notifications
           WHERE company_id = ? AND (user_id = ? OR (user_id IS NULL AND employee_id = ?))
           ORDER BY read_at IS NULL DESC, created_at DESC, id DESC LIMIT 200""",
        (user["company_id"], user["id"], user.get("employee_id") or 0),
    )
    return render_template("notifications.html", rows=rows, page_title="الإشعارات")


@bp.post("/notifications/<int:notification_id>/read")
@login_required
def mark_read(notification_id: int):
    user = g.user
    execute(
        """UPDATE notifications SET read_at = ?
           WHERE id = ? AND company_id = ?
             AND (user_id = ? OR (user_id IS NULL AND employee_id = ?))""",
        (now_str(), notification_id, user["company_id"], user["id"], user.get("employee_id") or 0),
    )
    return redirect(request.form.get("next") or url_for("notifications.index"))


@bp.post("/notifications/read-all")
@login_required
def read_all():
    user = g.user
    execute(
        """UPDATE notifications SET read_at = ?
           WHERE company_id = ? AND read_at IS NULL
             AND (user_id = ? OR (user_id IS NULL AND employee_id = ?))""",
        (now_str(), user["company_id"], user["id"], user.get("employee_id") or 0),
    )
    flash("تم تعليم جميع الإشعارات كمقروءة.", "info")
    return redirect(url_for("notifications.index"))
