from __future__ import annotations

import secrets
from collections import defaultdict, deque
from datetime import datetime, timedelta
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from ..db import execute, query_one
from ..permissions import can_approve, is_readonly
from ..utils import now_str

bp = Blueprint("auth", __name__)

_failed_logins: dict[str, deque] = defaultdict(deque)
MAX_FAILURES = 8
LOCK_WINDOW = timedelta(minutes=10)


def csrf_token() -> str:
    token = session.get("_csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf"] = token
    return token


def _verify_csrf() -> None:
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    sent = request.form.get("_csrf") or request.headers.get("X-CSRF-Token", "")
    expected = session.get("_csrf")
    if not expected or not sent or not secrets.compare_digest(sent, expected):
        abort(400, description="رمز الحماية (CSRF) غير صالح. أعد تحميل الصفحة وحاول مجدداً.")


def load_logged_in_user() -> None:
    user_id = session.get("user_id")
    if not user_id:
        g.user = None
        return
    row = query_one(
        """
        SELECT u.*, c.name AS company_name, b.name AS branch_name, d.name AS department_name,
               e.full_name AS employee_name, e.employee_no, e.id AS emp_id
        FROM users u
        JOIN companies c ON c.id = u.company_id
        LEFT JOIN branches b ON b.id = u.branch_id
        LEFT JOIN departments d ON d.id = u.department_id
        LEFT JOIN employees e ON e.id = u.employee_id
        WHERE u.id = ? AND u.active = 1
        """,
        (user_id,),
    )
    g.user = dict(row) if row else None
    if not row:
        session.clear()


def _login_key(username: str) -> str:
    return f"{username.lower().strip()}|{request.remote_addr or '-'}"


def _is_locked(key: str) -> bool:
    attempts = _failed_logins[key]
    cutoff = datetime.now() - LOCK_WINDOW
    while attempts and attempts[0] < cutoff:
        attempts.popleft()
    return len(attempts) >= MAX_FAILURES


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.get("user"):
        return redirect(url_for("dashboard.index"))
    next_url = request.args.get("next") or request.form.get("next") or ""
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("dashboard.index")

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        key = _login_key(username)
        if _is_locked(key):
            flash("تم إيقاف المحاولات مؤقتاً بسبب كثرة الأخطاء. حاول بعد 10 دقائق.", "danger")
            return render_template("login.html", next_url=next_url), 429

        row = query_one(
            """
            SELECT u.*, c.name AS company_name FROM users u
            JOIN companies c ON c.id = u.company_id
            WHERE lower(u.username) = lower(?) AND u.active = 1
            """,
            (username,),
        )
        if row and check_password_hash(row["password_hash"], password):
            _failed_logins.pop(key, None)
            session.clear()
            session["user_id"] = row["id"]
            session["_csrf"] = secrets.token_urlsafe(32)
            session.permanent = True
            execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_str(), row["id"]))
            execute(
                "INSERT INTO audit_logs (company_id, user_id, username, action, entity, entity_id, ip) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row["company_id"], row["id"], row["username"], "login", "session", str(row["id"]), request.remote_addr),
            )
            flash(f"مرحباً {row['full_name']}، تم تسجيل الدخول بنجاح.", "success")
            return redirect(next_url)
        _failed_logins[key].append(datetime.now())
        flash("اسم المستخدم أو كلمة المرور غير صحيحة.", "danger")
        return render_template("login.html", next_url=next_url), 401

    return render_template("login.html", next_url=next_url)

@bp.route("/profile", methods=["GET", "POST"])
def profile():
    if not g.get("user"):
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not check_password_hash(g.user["password_hash"], current_password):
            flash("كلمة المرور الحالية غير صحيحة.", "danger")

        elif len(new_password) < 12:
            flash("كلمة المرور الجديدة يجب أن تكون 12 حرفاً على الأقل.", "danger")

        elif new_password != confirm_password:
            flash("تأكيد كلمة المرور غير مطابق.", "danger")

        else:
            execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (generate_password_hash(new_password), g.user["id"]),
            )
            execute(
                "INSERT INTO audit_logs (company_id, user_id, username, action, entity, entity_id, ip) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    g.user["company_id"],
                    g.user["id"],
                    g.user["username"],
                    "change_password",
                    "user",
                    str(g.user["id"]),
                    request.remote_addr,
                ),
            )
            # لم تعد كلمة المرور المؤقتة الأولى مطلوبة بعد تغييرها.
            initial_password_file = Path(current_app.instance_path) / "initial_admin_password.txt"
            if initial_password_file.exists():
                initial_password_file.unlink()
            flash("تم تغيير كلمة المرور بنجاح.", "success")
            return redirect(url_for("auth.profile"))

    return render_template("profile.html")
@bp.post("/logout")
def logout():
    if g.get("user"):
        execute(
            "INSERT INTO audit_logs (company_id, user_id, username, action, entity, entity_id, ip) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (g.user["company_id"], g.user["id"], g.user["username"], "logout", "session", str(g.user["id"]), request.remote_addr),
        )
    session.clear()
    flash("تم تسجيل الخروج.", "info")
    return redirect(url_for("auth.login"))


def init_app(app) -> None:
    app.before_request(load_logged_in_user)
    app.before_request(_verify_csrf)
    app.register_blueprint(bp)
    app.context_processor(
        lambda: {
            "csrf_token": csrf_token,
            "current_user": g.get("user"),
            "can_approve": can_approve(g.get("user")),
            "is_readonly": is_readonly(g.get("user")),
        }
    )
