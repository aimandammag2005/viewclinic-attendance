from __future__ import annotations

from functools import wraps

from flask import abort, flash, g, redirect, request, session, url_for

PERMISSIONS = {
    "admin": {
        "employees", "schedules", "attendance", "leaves", "corrections", "overtime",
        "reports", "org", "holidays", "devices", "settings", "audit.read",
        "notifications", "users", "payroll", "team.view", "self",
    },
    "hr": {
        "employees", "schedules", "attendance", "leaves", "corrections", "overtime",
        "reports", "org.view", "holidays", "devices", "settings.view", "audit.read",
        "notifications", "team.view", "self",
    },
    "manager": {
        "team.view", "attendance.view", "leaves.decide", "corrections.decide",
        "overtime.decide", "reports", "notifications", "self",
    },
    "employee": {"self", "notifications"},
    "auditor": {"audit.read", "reports", "attendance.view", "team.view", "notifications", "self"},
}

READONLY_ROLES = {"auditor"}


def has_perm(user, perm: str) -> bool:
    if not user:
        return False
    perms = PERMISSIONS.get(user["role"], set())
    if perm in perms:
        return True
    # منح تلقائي للصلاحيات الفرعية عند امتلاك صلاحية أعلى
    if "." in perm and perm.split(".")[0] in perms:
        return True
    return False


def can_approve(user) -> bool:
    return bool(user and user["role"] in {"admin", "hr", "manager"})


def is_readonly(user) -> bool:
    return bool(user and user["role"] in READONLY_ROLES)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            if request.path.startswith("/api/"):
                return {"error": "unauthorized"}, 401
            flash("يرجى تسجيل الدخول للمتابعة.", "warning")
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


def roles_required(*roles: str):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if g.user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def permission_required(perm: str):
    def decorator(view):
        @wraps(view)
        @login_required
        def wrapped(*args, **kwargs):
            if not has_perm(g.user, perm):
                abort(403)
            return view(*args, **kwargs)

        return wrapped

    return decorator


def write_required(view):
    """يمنع أي عملية كتابة من الأدوار للقراءة فقط (المدقق)."""

    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if is_readonly(g.user):
            abort(403)
        return view(*args, **kwargs)

    return wrapped
