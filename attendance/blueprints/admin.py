from __future__ import annotations

import io
from datetime import timedelta
from pathlib import Path

from flask import (
    Blueprint, abort, current_app, flash, g, redirect, render_template, request, send_file, url_for,
)
from werkzeug.security import generate_password_hash

from ..db import execute, get_db, get_settings, insert, query, query_one, set_setting
from ..permissions import has_perm, login_required, roles_required
from ..services import audit, notify, scoped_employees
from ..utils import parse_bool, parse_date, safe_int, today

bp = Blueprint("admin", __name__)

ROLES = {
    "admin": "مدير النظام",
    "hr": "الموارد البشرية",
    "manager": "مدير فرع/قسم",
    "employee": "موظف",
    "auditor": "مدقق",
}


# ---------------------------------------------------------------------------
# المستخدمون
# ---------------------------------------------------------------------------

@bp.get("/admin/users")
@login_required
@roles_required("admin")
def users():
    rows = query(
        """SELECT u.*, b.name AS branch_name, d.name AS department_name, e.full_name AS employee_name
           FROM users u
           LEFT JOIN branches b ON b.id = u.branch_id
           LEFT JOIN departments d ON d.id = u.department_id
           LEFT JOIN employees e ON e.id = u.employee_id
           WHERE u.company_id = ? ORDER BY u.active DESC, u.full_name""",
        (g.user["company_id"],),
    )
    employees = query(
        "SELECT id, full_name, employee_no FROM employees WHERE company_id = ? AND status = 'active' ORDER BY full_name",
        (g.user["company_id"],),
    )
    return render_template("users.html", users=rows, roles=ROLES, employees=employees,
                           page_title="المستخدمون والصلاحيات")


@bp.route("/admin/users/new", methods=["GET", "POST"])
@login_required
@roles_required("admin")
def user_new():
    if request.method == "POST":
        form = request.form
        username = form.get("username", "").strip().lower()
        password = form.get("password", "")
        full_name = form.get("full_name", "").strip()
        role = form.get("role", "employee")
        errors = []
        if not username or not password or not full_name:
            errors.append("اسم المستخدم والاسم الكامل وكلمة المرور مطلوبة.")
        if len(password) < 8:
            errors.append("كلمة المرور يجب أن تكون 8 أحرف على الأقل.")
        if role not in ROLES:
            errors.append("الدور غير صالح.")
        if query_one("SELECT id FROM users WHERE lower(username) = lower(?)", (username,)):
            errors.append("اسم المستخدم مستخدم مسبقاً.")
        branch_id = safe_int(form.get("branch_id")) or None
        department_id = safe_int(form.get("department_id")) or None
        employee_id = safe_int(form.get("employee_id")) or None
        if employee_id and query_one(
            "SELECT id FROM users WHERE employee_id = ? AND active = 1", (employee_id,)
        ):
            errors.append("ملف الموظف مرتبط بمستخدم نشط آخر.")
        if errors:
            for e in errors:
                flash(e, "danger")
            return redirect(url_for("admin.user_new"))
        user_id = insert(
            """INSERT INTO users (company_id, branch_id, department_id, employee_id, username,
               password_hash, full_name, role, active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)""",
            (g.user["company_id"], branch_id, department_id, employee_id, username,
             generate_password_hash(password), full_name, role),
        )
        audit(g.user["company_id"], g.user, "user.create", "user", user_id,
              new={"username": username, "role": role, "full_name": full_name})
        flash("تم إنشاء المستخدم.", "success")
        return redirect(url_for("admin.users"))
    branches = query("SELECT * FROM branches WHERE company_id = ? ORDER BY name", (g.user["company_id"],))
    departments = query("SELECT * FROM departments WHERE company_id = ? ORDER BY name", (g.user["company_id"],))
    employees = query(
        "SELECT id, full_name, employee_no FROM employees WHERE company_id = ? AND status = 'active' ORDER BY full_name",
        (g.user["company_id"],),
    )
    return render_template("user_form.html", user=None, roles=ROLES, branches=branches,
                           departments=departments, employees=employees,
                           page_title="إضافة مستخدم")


@bp.route("/admin/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required("admin")
def user_edit(user_id: int):
    user_row = query_one(
        "SELECT * FROM users WHERE id = ? AND company_id = ?", (user_id, g.user["company_id"])
    )
    if not user_row:
        abort(404)
    if request.method == "POST":
        form = request.form
        role = form.get("role", user_row["role"])
        if role not in ROLES:
            flash("الدور غير صالح.", "danger")
            return redirect(url_for("admin.user_edit", user_id=user_id))
        if user_id == g.user["id"] and role != "admin":
            flash("لا يمكنك إزالة صلاحية مدير النظام عن حسابك الحالي.", "danger")
            return redirect(url_for("admin.user_edit", user_id=user_id))
        active = 1 if form.get("active") == "1" else 0
        if user_id == g.user["id"] and not active:
            flash("لا يمكنك تعطيل حسابك الحالي.", "danger")
            return redirect(url_for("admin.user_edit", user_id=user_id))
        employee_id = safe_int(form.get("employee_id")) or None
        execute(
            """UPDATE users SET full_name = ?, role = ?, branch_id = ?, department_id = ?,
               employee_id = ?, active = ? WHERE id = ?""",
            (
                form.get("full_name", user_row["full_name"]).strip() or user_row["full_name"],
                role, safe_int(form.get("branch_id")) or None, safe_int(form.get("department_id")) or None,
                employee_id, active, user_id,
            ),
        )
        new_password = form.get("password", "").strip()
        if new_password:
            if len(new_password) < 8:
                flash("لم يتم تغيير كلمة المرور: يجب أن تكون 8 أحرف على الأقل.", "warning")
            else:
                execute("UPDATE users SET password_hash = ? WHERE id = ?",
                        (generate_password_hash(new_password), user_id))
        audit(g.user["company_id"], g.user, "user.update", "user", user_id,
              old={"role": user_row["role"], "active": user_row["active"]},
              new={"role": role, "active": active})
        flash("تم تحديث المستخدم.", "success")
        return redirect(url_for("admin.users"))
    branches = query("SELECT * FROM branches WHERE company_id = ? ORDER BY name", (g.user["company_id"],))
    departments = query("SELECT * FROM departments WHERE company_id = ? ORDER BY name", (g.user["company_id"],))
    employees = query(
        "SELECT id, full_name, employee_no FROM employees WHERE company_id = ? AND status = 'active' ORDER BY full_name",
        (g.user["company_id"],),
    )
    return render_template("user_form.html", user=dict(user_row), roles=ROLES, branches=branches,
                           departments=departments, employees=employees, page_title="تعديل مستخدم")


@bp.post("/admin/users/<int:user_id>/toggle")
@login_required
@roles_required("admin")
def user_toggle(user_id: int):
    if user_id == g.user["id"]:
        flash("لا يمكنك تعطيل حسابك الحالي.", "danger")
        return redirect(url_for("admin.users"))
    row = query_one("SELECT * FROM users WHERE id = ? AND company_id = ?", (user_id, g.user["company_id"]))
    if not row:
        abort(404)
    new_active = 0 if row["active"] else 1
    execute("UPDATE users SET active = ? WHERE id = ?", (new_active, user_id))
    audit(g.user["company_id"], g.user, "user.toggle", "user", user_id,
          old={"active": row["active"]}, new={"active": new_active})
    flash("تم تفعيل المستخدم." if new_active else "تم تعطيل المستخدم.", "success")
    return redirect(url_for("admin.users"))


# ---------------------------------------------------------------------------
# الشركة والفروع والأقسام
# ---------------------------------------------------------------------------

@bp.get("/admin/org")
@login_required
def org():
    user = g.user
    if user["role"] not in {"admin", "hr", "auditor"}:
        abort(403)
    company = query_one("SELECT * FROM companies WHERE id = ?", (user["company_id"],))
    branches = query(
        """SELECT b.*, COUNT(e.id) AS employee_count FROM branches b
           LEFT JOIN employees e ON e.branch_id = b.id AND e.status = 'active'
           WHERE b.company_id = ? GROUP BY b.id ORDER BY b.name""",
        (user["company_id"],),
    )
    departments = query(
        """SELECT d.*, b.name AS branch_name, COUNT(e.id) AS employee_count FROM departments d
           JOIN branches b ON b.id = d.branch_id
           LEFT JOIN employees e ON e.department_id = d.id AND e.status = 'active'
           WHERE d.company_id = ? GROUP BY d.id ORDER BY b.name, d.name""",
        (user["company_id"],),
    )
    return render_template("org.html", company=company, branches=branches, departments=departments,
                           page_title="الشركة والفروع")


@bp.post("/admin/company")
@login_required
@roles_required("admin")
def update_company():
    name = request.form.get("name", "").strip()
    timezone = request.form.get("timezone", "").strip() or "Asia/Riyadh"
    if name:
        execute("UPDATE companies SET name = ?, timezone = ? WHERE id = ?",
                (name, timezone, g.user["company_id"]))
        set_setting(g.user["company_id"], "company_display_name", name)
        audit(g.user["company_id"], g.user, "company.update", "company", g.user["company_id"],
              new={"name": name, "timezone": timezone})
        flash("تم تحديث بيانات الشركة.", "success")
    return redirect(url_for("admin.org"))


@bp.post("/admin/branches")
@login_required
@roles_required("admin")
def add_branch():
    name = request.form.get("name", "").strip()
    if not name:
        flash("اسم الفرع مطلوب.", "danger")
        return redirect(url_for("admin.org"))
    branch_id = insert(
        "INSERT INTO branches (company_id, name, address, timezone, workdays) VALUES (?, ?, ?, ?, ?)",
        (g.user["company_id"], name, request.form.get("address", "").strip(),
         request.form.get("timezone", "").strip() or "Asia/Riyadh",
         ",".join(request.form.getlist("workdays")) or "7,1,2,3,4"),
    )
    audit(g.user["company_id"], g.user, "branch.create", "branch", branch_id, new={"name": name})
    flash("تمت إضافة الفرع.", "success")
    return redirect(url_for("admin.org"))


@bp.post("/admin/branches/<int:branch_id>/update")
@login_required
@roles_required("admin")
def update_branch(branch_id: int):
    branch = query_one("SELECT * FROM branches WHERE id = ? AND company_id = ?",
                       (branch_id, g.user["company_id"]))
    if not branch:
        abort(404)
    name = request.form.get("name", "").strip() or branch["name"]
    execute(
        "UPDATE branches SET name = ?, address = ?, timezone = ?, workdays = ? WHERE id = ?",
        (name, request.form.get("address", "").strip(), request.form.get("timezone", branch["timezone"]),
         ",".join(request.form.getlist("workdays")) or branch["workdays"], branch_id),
    )
    audit(g.user["company_id"], g.user, "branch.update", "branch", branch_id,
          old={"name": branch["name"]}, new={"name": name})
    flash("تم تحديث الفرع.", "success")
    return redirect(url_for("admin.org"))


@bp.post("/admin/departments")
@login_required
@roles_required("admin")
def add_department():
    name = request.form.get("name", "").strip()
    branch_id = safe_int(request.form.get("branch_id"))
    if not name or not query_one("SELECT id FROM branches WHERE id = ? AND company_id = ?",
                                 (branch_id, g.user["company_id"])):
        flash("اسم القسم والفرع مطلوبان.", "danger")
        return redirect(url_for("admin.org"))
    dept_id = insert(
        "INSERT INTO departments (company_id, branch_id, name) VALUES (?, ?, ?)",
        (g.user["company_id"], branch_id, name),
    )
    audit(g.user["company_id"], g.user, "department.create", "department", dept_id, new={"name": name})
    flash("تمت إضافة القسم.", "success")
    return redirect(url_for("admin.org"))


@bp.post("/admin/departments/<int:dept_id>/update")
@login_required
@roles_required("admin")
def update_department(dept_id: int):
    dept = query_one("SELECT * FROM departments WHERE id = ? AND company_id = ?",
                     (dept_id, g.user["company_id"]))
    if not dept:
        abort(404)
    name = request.form.get("name", "").strip() or dept["name"]
    execute("UPDATE departments SET name = ? WHERE id = ?", (name, dept_id))
    audit(g.user["company_id"], g.user, "department.update", "department", dept_id,
          old={"name": dept["name"]}, new={"name": name})
    flash("تم تحديث القسم.", "success")
    return redirect(url_for("admin.org"))


# ---------------------------------------------------------------------------
# العطلات
# ---------------------------------------------------------------------------

@bp.get("/admin/holidays")
@login_required
def holidays():
    if g.user["role"] not in {"admin", "hr", "auditor"}:
        abort(403)
    rows = query(
        """SELECT h.*, b.name AS branch_name FROM holidays h
           LEFT JOIN branches b ON b.id = h.branch_id
           WHERE h.company_id = ? ORDER BY h.date DESC""",
        (g.user["company_id"],),
    )
    branches = query("SELECT * FROM branches WHERE company_id = ? ORDER BY name",
                     (g.user["company_id"],))
    return render_template("holidays.html", rows=rows, branches=branches,
                           page_title="العطلات الرسمية")


@bp.post("/admin/holidays")
@login_required
@roles_required("admin", "hr")
def add_holiday():
    name = request.form.get("name", "").strip()
    d = parse_date(request.form.get("date"))
    if not name or not d:
        flash("اسم العطلة والتاريخ مطلوبان.", "danger")
        return redirect(url_for("admin.holidays"))
    branch_id = safe_int(request.form.get("branch_id")) or None
    holiday_id = insert(
        "INSERT INTO holidays (company_id, branch_id, name, date) VALUES (?, ?, ?, ?)",
        (g.user["company_id"], branch_id, name, d.isoformat()),
    )
    audit(g.user["company_id"], g.user, "holiday.create", "holiday", holiday_id,
          new={"name": name, "date": d.isoformat(), "branch_id": branch_id})
    flash("تمت إضافة العطلة.", "success")
    return redirect(url_for("admin.holidays"))


@bp.post("/admin/holidays/<int:holiday_id>/delete")
@login_required
@roles_required("admin", "hr")
def delete_holiday(holiday_id: int):
    row = query_one("SELECT * FROM holidays WHERE id = ? AND company_id = ?",
                    (holiday_id, g.user["company_id"]))
    if not row:
        abort(404)
    execute("DELETE FROM holidays WHERE id = ?", (holiday_id,))
    audit(g.user["company_id"], g.user, "holiday.delete", "holiday", holiday_id,
          old={"name": row["name"], "date": row["date"]})
    flash("تم حذف العطلة.", "success")
    return redirect(url_for("admin.holidays"))


# ---------------------------------------------------------------------------
# الأجهزة
# ---------------------------------------------------------------------------

@bp.get("/admin/devices")
@login_required
def devices():
    if g.user["role"] not in {"admin", "hr", "auditor"}:
        abort(403)
    rows = query(
        """SELECT d.*, b.name AS branch_name FROM devices d
           LEFT JOIN branches b ON b.id = d.branch_id
           WHERE d.company_id = ? ORDER BY d.name""",
        (g.user["company_id"],),
    )
    branches = query("SELECT * FROM branches WHERE company_id = ? ORDER BY name",
                     (g.user["company_id"],))
    return render_template("devices.html", rows=rows, branches=branches,
                           page_title="أجهزة الحضور")


@bp.post("/admin/devices")
@login_required
@roles_required("admin", "hr")
def add_device():
    name = request.form.get("name", "").strip()
    code = request.form.get("code", "").strip().upper()
    if not name or not code:
        flash("اسم الجهاز ورمزه مطلوبان.", "danger")
        return redirect(url_for("admin.devices"))
    if query_one("SELECT id FROM devices WHERE code = ?", (code,)):
        flash("رمز الجهاز مستخدم مسبقاً.", "danger")
        return redirect(url_for("admin.devices"))
    device_id = insert(
        "INSERT INTO devices (company_id, branch_id, name, code, kind, active) VALUES (?, ?, ?, ?, ?, 1)",
        (g.user["company_id"], safe_int(request.form.get("branch_id")) or None, name, code,
         request.form.get("kind", "kiosk")),
    )
    audit(g.user["company_id"], g.user, "device.create", "device", device_id,
          new={"name": name, "code": code})
    flash("تمت إضافة الجهاز.", "success")
    return redirect(url_for("admin.devices"))


@bp.post("/admin/devices/<int:device_id>/toggle")
@login_required
@roles_required("admin", "hr")
def toggle_device(device_id: int):
    row = query_one("SELECT * FROM devices WHERE id = ? AND company_id = ?",
                    (device_id, g.user["company_id"]))
    if not row:
        abort(404)
    new_active = 0 if row["active"] else 1
    execute("UPDATE devices SET active = ? WHERE id = ?", (new_active, device_id))
    audit(g.user["company_id"], g.user, "device.toggle", "device", device_id,
          old={"active": row["active"]}, new={"active": new_active})
    flash("تم تفعيل الجهاز." if new_active else "تم تعطيل الجهاز.", "success")
    return redirect(url_for("admin.devices"))


# ---------------------------------------------------------------------------
# الإعدادات
# ---------------------------------------------------------------------------

SETTING_FIELDS = {
    "duplicate_window_minutes": ("نافذة منع التسجيل المكرر (دقائق)", "number"),
    "face_enabled": ("تفعيل التحقق بالوجه", "bool"),
    "face_require_liveness": ("إلزام فحص الحيوية", "bool"),
    "fallback_methods": ("طرق التحقق البديلة", "text"),
    "auto_deduct_break": ("خصم الاستراحة تلقائياً", "bool"),
    "late_alert_after_minutes": ("التنبيه عند التأخير بعد (دقيقة)", "number"),
    "overtime_requires_approval": ("العمل الإضافي يتطلب اعتماداً", "bool"),
    "biometric_retention_days": ("مدة الاحتفاظ بالبيانات البيومترية (يوم)", "number"),
}


@bp.get("/admin/settings")
@login_required
def settings():
    if g.user["role"] not in {"admin", "hr", "auditor"}:
        abort(403)
    values = get_settings(g.user["company_id"])
    return render_template("settings.html", values=values, fields=SETTING_FIELDS,
                           page_title="إعدادات النظام")


@bp.post("/admin/settings")
@login_required
@roles_required("admin")
def save_settings():
    old = get_settings(g.user["company_id"])
    for key, (_, kind) in SETTING_FIELDS.items():
        if kind == "bool":
            value = "1" if request.form.get(key) == "1" else "0"
        else:
            value = request.form.get(key, old.get(key, "")).strip()
        set_setting(g.user["company_id"], key, value)
    audit(g.user["company_id"], g.user, "settings.update", "company_settings", g.user["company_id"],
          old={k: old.get(k) for k in SETTING_FIELDS}, new=get_settings(g.user["company_id"]))
    flash("تم حفظ الإعدادات.", "success")
    return redirect(url_for("admin.settings"))


# ---------------------------------------------------------------------------
# سجل التدقيق والنسخ الاحتياطي
# ---------------------------------------------------------------------------

@bp.get("/admin/audit")
@login_required
def audit_log():
    if not has_perm(g.user, "audit.read"):
        abort(403)
    start = parse_date(request.args.get("from"), today() - timedelta(days=30))
    end = parse_date(request.args.get("to"), today())
    q = request.args.get("q", "").strip()
    action = request.args.get("action", "").strip()
    sql = """SELECT a.*, u.full_name AS user_full_name FROM audit_logs a
             LEFT JOIN users u ON u.id = a.user_id
             WHERE a.company_id = ? AND substr(a.created_at,1,10) BETWEEN ? AND ?"""
    params: list = [g.user["company_id"], start.isoformat(), end.isoformat()]
    if q:
        sql += " AND (a.username LIKE ? OR a.entity LIKE ? OR a.entity_id LIKE ? OR a.new_value LIKE ?)"
        params.extend([f"%{q}%"] * 4)
    if action:
        sql += " AND a.action LIKE ?"
        params.append(f"%{action}%")
    sql += " ORDER BY a.created_at DESC, a.id DESC LIMIT 1000"
    rows = query(sql, params)
    return render_template("audit.html", rows=rows, start=start, end=end, q=q, action=action,
                           page_title="سجل التدقيق")


@bp.get("/admin/backup")
@login_required
@roles_required("admin")
def backup():
    audit(g.user["company_id"], g.user, "backup.download", "database", "attendance.db")
    db = get_db()
    db.execute("PRAGMA wal_checkpoint(FULL)")
    db.commit()
    path = Path(current_app.config["DATABASE"])
    return send_file(path, as_attachment=True,
                     download_name=f"attendance-backup-{today().isoformat()}.db")
