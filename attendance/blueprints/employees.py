from __future__ import annotations

import csv
import io
from datetime import date, timedelta

from flask import (
    Blueprint, abort, flash, g, redirect, render_template, request, send_file, url_for,
)
from werkzeug.security import generate_password_hash

from ..db import execute, insert, query, query_one
from ..permissions import has_perm, login_required, roles_required
from ..services import (
    audit, enroll_biometric, get_visible_employee, leave_balance_summary,
    monthly_employee_stats, revoke_biometric, scoped_employees, summary_for,
)
from ..utils import (
    fmt_short_date, month_bounds, parse_date, safe_int, today,
)

bp = Blueprint("employees", __name__)

EMPLOYEE_TYPES = {"full": "دوام كامل", "part": "دوام جزئي", "contract": "عقد"}


def _branches(company_id: int):
    return query("SELECT * FROM branches WHERE company_id = ? ORDER BY name", (company_id,))


def _departments(company_id: int):
    return query(
        """SELECT d.*, b.name AS branch_name FROM departments d
           JOIN branches b ON b.id = d.branch_id
           WHERE d.company_id = ? ORDER BY b.name, d.name""",
        (company_id,),
    )


def _schedules(company_id: int):
    return query("SELECT * FROM work_schedules WHERE company_id = ? AND active = 1 ORDER BY name", (company_id,))


def _can_manage(user) -> bool:
    return user["role"] in {"admin", "hr"}


@bp.get("/employees")
@login_required
def index():
    user = g.user
    if user["role"] == "employee":
        return redirect(url_for("employees.detail", employee_id=user.get("employee_id") or 0))
    q = request.args.get("q", "").strip()
    branch_id = safe_int(request.args.get("branch"))
    department_id = safe_int(request.args.get("department"))
    state = request.args.get("state", "active")
    employees = scoped_employees(user, include_archived=state != "active")
    if state == "archived":
        employees = [e for e in employees if e["status"] == "archived"]
    if q:
        needle = q.lower()
        employees = [e for e in employees if needle in e["full_name"].lower()
                     or needle in (e["employee_no"] or "").lower()
                     or needle in (e["job_title"] or "").lower()]
    if branch_id:
        employees = [e for e in employees if e["branch_id"] == branch_id]
    if department_id:
        employees = [e for e in employees if e["department_id"] == department_id]
    return render_template(
        "employees.html", employees=employees, branches=_branches(user["company_id"]),
        departments=_departments(user["company_id"]), q=q, branch_id=branch_id,
        department_id=department_id, state=state, page_title="الموظفون",
    )


@bp.route("/employees/new", methods=["GET", "POST"])
@login_required
@roles_required("admin", "hr")
def create():
    user = g.user
    if request.method == "POST":
        form = request.form
        employee_no = form.get("employee_no", "").strip()
        full_name = form.get("full_name", "").strip()
        branch_id = safe_int(form.get("branch_id"))
        department_id = safe_int(form.get("department_id")) or None
        schedule_id = safe_int(form.get("schedule_id"))
        errors = []
        if not employee_no:
            errors.append("رقم الموظف مطلوب.")
        if not full_name:
            errors.append("اسم الموظف مطلوب.")
        if not query_one("SELECT id FROM branches WHERE id = ? AND company_id = ?", (branch_id, user["company_id"])):
            errors.append("الفرع غير صالح.")
        if department_id and not query_one(
            "SELECT id FROM departments WHERE id = ? AND company_id = ?", (department_id, user["company_id"])
        ):
            errors.append("القسم غير صالح.")
        if query_one("SELECT id FROM employees WHERE company_id = ? AND employee_no = ?", (user["company_id"], employee_no)):
            errors.append("رقم الموظف مستخدم مسبقاً في هذه الشركة.")
        pin = form.get("pin", "").strip()
        if pin and (not pin.isdigit() or len(pin) < 4):
            errors.append("رمز PIN يجب أن يكون 4 أرقام على الأقل.")
        if errors:
            for error in errors:
                flash(error, "danger")
            return render_template(
                "employee_form.html", employee=None, branches=_branches(user["company_id"]),
                departments=_departments(user["company_id"]), schedules=_schedules(user["company_id"]),
                types=EMPLOYEE_TYPES, page_title="إضافة موظف",
            ), 400

        employee_id = insert(
            """INSERT INTO employees
               (company_id, branch_id, department_id, employee_no, full_name, phone, email,
                job_title, hire_date, status, employment_type, pin_hash, face_consent, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, 0, datetime('now','localtime'))""",
            (
                user["company_id"], branch_id, department_id, employee_no, full_name,
                form.get("phone", "").strip(), form.get("email", "").strip(),
                form.get("job_title", "").strip(), form.get("hire_date") or None,
                form.get("employment_type", "full"),
                generate_password_hash(pin) if pin else None,
            ),
        )
        if schedule_id:
            execute(
                """INSERT INTO employee_shift_assignments
                   (company_id, employee_id, schedule_id, effective_from, created_by)
                   VALUES (?, ?, ?, ?, ?)""",
                (user["company_id"], employee_id, schedule_id, form.get("effective_from") or today().isoformat(), user["id"]),
            )
        audit(user["company_id"], user, "employee.create", "employee", employee_id,
              new={"employee_no": employee_no, "full_name": full_name, "branch_id": branch_id})
        flash("تمت إضافة الموظف بنجاح. يمكنك الآن تسجيل بصمة الوجه ورمز PIN إذا لزم.", "success")
        return redirect(url_for("employees.detail", employee_id=employee_id))

    return render_template(
        "employee_form.html", employee=None, branches=_branches(user["company_id"]),
        departments=_departments(user["company_id"]), schedules=_schedules(user["company_id"]),
        types=EMPLOYEE_TYPES, page_title="إضافة موظف",
    )


@bp.get("/employees/<int:employee_id>")
@login_required
def detail(employee_id: int):
    user = g.user
    employee = get_visible_employee(user, employee_id)
    if not employee:
        abort(404)
    start, end = month_bounds()
    stats = monthly_employee_stats(user, start, end)
    stat = next((s for s in stats if s["employee"]["id"] == employee_id), None)
    if stat is None:
        stat = {
            "present_days": 0, "late_days": 0, "absent_days": 0, "leave_days": 0,
            "worked_minutes": 0, "late_minutes": 0, "early_minutes": 0,
            "overtime_minutes": 0, "short_minutes": 0, "incomplete_days": 0,
            "approved_overtime_hours": 0,
        }
    schedule = query_one(
        """SELECT s.*, a.effective_from FROM employee_shift_assignments a
           JOIN work_schedules s ON s.id = a.schedule_id
           WHERE a.employee_id = ? AND a.effective_from <= ?
           ORDER BY a.effective_from DESC, a.id DESC LIMIT 1""",
        (employee_id, today().isoformat()),
    )
    assignments = query(
        """SELECT a.*, s.name AS schedule_name, u.full_name AS created_by_name
           FROM employee_shift_assignments a
           JOIN work_schedules s ON s.id = a.schedule_id
           LEFT JOIN users u ON u.id = a.created_by
           WHERE a.employee_id = ? ORDER BY a.effective_from DESC, a.id DESC""",
        (employee_id,),
    )
    transfers = query(
        """SELECT t.*, b1.name AS from_branch, d1.name AS from_department,
                  b2.name AS to_branch, d2.name AS to_department
           FROM employee_transfers t
           LEFT JOIN branches b1 ON b1.id = t.from_branch_id
           LEFT JOIN departments d1 ON d1.id = t.from_department_id
           LEFT JOIN branches b2 ON b2.id = t.to_branch_id
           LEFT JOIN departments d2 ON d2.id = t.to_department_id
           WHERE t.employee_id = ? ORDER BY t.transferred_at DESC""",
        (employee_id,),
    )
    events = query(
        """SELECT * FROM attendance_events WHERE employee_id = ?
           ORDER BY event_time DESC, id DESC LIMIT 20""",
        (employee_id,),
    )
    biometric = query_one(
        "SELECT * FROM biometric_templates WHERE employee_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
        (employee_id,),
    )
    balances = leave_balance_summary(employee)
    recent_summaries = []
    for offset in range(0, 7):
        d = today() - timedelta(days=offset)
        recent_summaries.append(summary_for(employee, d, persist=False))
    return render_template(
        "employee_detail.html", employee=employee, stat=stat, schedule=schedule,
        assignments=assignments, transfers=transfers, events=events, biometric=biometric,
        balances=balances, recent_summaries=recent_summaries,
        branches=_branches(user["company_id"]), departments=_departments(user["company_id"]),
        schedules=_schedules(user["company_id"]), types=EMPLOYEE_TYPES,
        month_start=start, month_end=end, page_title=employee["full_name"],
    )


@bp.route("/employees/<int:employee_id>/edit", methods=["GET", "POST"])
@login_required
@roles_required("admin", "hr")
def edit(employee_id: int):
    user = g.user
    employee = get_visible_employee(user, employee_id)
    if not employee:
        abort(404)
    if request.method == "POST":
        form = request.form
        full_name = form.get("full_name", "").strip()
        employee_no = form.get("employee_no", "").strip()
        branch_id = safe_int(form.get("branch_id"))
        department_id = safe_int(form.get("department_id")) or None
        errors = []
        if not full_name or not employee_no:
            errors.append("اسم الموظف ورقمه مطلوبان.")
        if query_one(
            "SELECT id FROM employees WHERE company_id = ? AND employee_no = ? AND id != ?",
            (user["company_id"], employee_no, employee_id),
        ):
            errors.append("رقم الموظف مستخدم لموظف آخر.")
        if not query_one("SELECT id FROM branches WHERE id = ? AND company_id = ?", (branch_id, user["company_id"])):
            errors.append("الفرع غير صالح.")
        if errors:
            for e in errors:
                flash(e, "danger")
            return redirect(url_for("employees.edit", employee_id=employee_id)), 400

        old = dict(employee)
        execute(
            """UPDATE employees SET employee_no = ?, full_name = ?, phone = ?, email = ?,
               job_title = ?, hire_date = ?, employment_type = ?, branch_id = ?, department_id = ?
               WHERE id = ?""",
            (
                employee_no, full_name, form.get("phone", "").strip(), form.get("email", "").strip(),
                form.get("job_title", "").strip(), form.get("hire_date") or None,
                form.get("employment_type", "full"),
                branch_id, department_id, employee_id,
            ),
        )
        if old["branch_id"] != branch_id or old["department_id"] != department_id:
            insert(
                """INSERT INTO employee_transfers
                   (company_id, employee_id, from_branch_id, from_department_id,
                    to_branch_id, to_department_id, note, created_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (user["company_id"], employee_id, old["branch_id"], old["department_id"],
                 branch_id, department_id, form.get("transfer_note", "").strip(), user["id"]),
            )
        audit(user["company_id"], user, "employee.update", "employee", employee_id,
              old={"name": old["full_name"], "branch_id": old["branch_id"], "department_id": old["department_id"]},
              new={"name": full_name, "branch_id": branch_id, "department_id": department_id})
        flash("تم تحديث ملف الموظف.", "success")
        return redirect(url_for("employees.detail", employee_id=employee_id))

    return render_template(
        "employee_form.html", employee=employee, branches=_branches(user["company_id"]),
        departments=_departments(user["company_id"]), schedules=_schedules(user["company_id"]),
        types=EMPLOYEE_TYPES, page_title="تعديل موظف",
    )


@bp.post("/employees/<int:employee_id>/archive")
@login_required
@roles_required("admin", "hr")
def archive(employee_id: int):
    user = g.user
    employee = get_visible_employee(user, employee_id)
    if not employee:
        abort(404)
    new_status = "active" if employee["status"] == "archived" else "archived"
    execute(
        "UPDATE employees SET status = ?, archived_at = ? WHERE id = ?",
        (new_status, None if new_status == "active" else f"{today().isoformat()} 00:00:00", employee_id),
    )
    audit(user["company_id"], user, "employee.archive" if new_status == "archived" else "employee.restore",
          "employee", employee_id, old={"status": employee["status"]}, new={"status": new_status})
    flash("تم أرشفة الموظف." if new_status == "archived" else "تمت إعادة الموظف إلى النشطين.", "success")
    return redirect(url_for("employees.detail", employee_id=employee_id))


@bp.post("/employees/<int:employee_id>/transfer")
@login_required
@roles_required("admin", "hr")
def transfer(employee_id: int):
    user = g.user
    employee = get_visible_employee(user, employee_id)
    if not employee:
        abort(404)
    branch_id = safe_int(request.form.get("branch_id"))
    department_id = safe_int(request.form.get("department_id")) or None
    note = request.form.get("note", "").strip()
    if not query_one("SELECT id FROM branches WHERE id = ? AND company_id = ?", (branch_id, user["company_id"])):
        flash("الفرع غير صالح.", "danger")
        return redirect(url_for("employees.detail", employee_id=employee_id))
    execute("UPDATE employees SET branch_id = ?, department_id = ? WHERE id = ?",
            (branch_id, department_id, employee_id))
    insert(
        """INSERT INTO employee_transfers
           (company_id, employee_id, from_branch_id, from_department_id, to_branch_id,
            to_department_id, note, created_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (user["company_id"], employee_id, employee["branch_id"], employee["department_id"],
         branch_id, department_id, note, user["id"]),
    )
    audit(user["company_id"], user, "employee.transfer", "employee", employee_id,
          old={"branch_id": employee["branch_id"], "department_id": employee["department_id"]},
          new={"branch_id": branch_id, "department_id": department_id, "note": note})
    flash("تم نقل الموظف مع حفظ سجل النقل.", "success")
    return redirect(url_for("employees.detail", employee_id=employee_id))


@bp.post("/employees/<int:employee_id>/pin")
@login_required
@roles_required("admin", "hr")
def set_pin(employee_id: int):
    user = g.user
    employee = get_visible_employee(user, employee_id)
    if not employee:
        abort(404)
    pin = request.form.get("pin", "").strip()
    if len(pin) < 4 or not pin.isdigit():
        flash("رمز PIN يجب أن يتكون من 4 أرقام على الأقل.", "danger")
        return redirect(url_for("employees.detail", employee_id=employee_id))
    execute("UPDATE employees SET pin_hash = ? WHERE id = ?", (generate_password_hash(pin), employee_id))
    audit(user["company_id"], user, "employee.pin_reset", "employee", employee_id,
          new={"pin": "تم تعيينه"})
    flash("تم تعيين رمز PIN لجهاز الحضور.", "success")
    return redirect(url_for("employees.detail", employee_id=employee_id))


@bp.route("/employees/<int:employee_id>/biometric", methods=["GET", "POST"])
@login_required
@roles_required("admin", "hr")
def biometric(employee_id: int):
    user = g.user
    employee = get_visible_employee(user, employee_id)
    if not employee:
        abort(404)
    if request.method == "POST":
        consent = request.form.get("consent") == "1"
        ok, message = enroll_biometric(
            employee, user, consent, frames=request.form.get("face_frames", "")
        )
        flash(message, "success" if ok else "danger")
        return redirect(url_for("employees.detail", employee_id=employee_id))
    from ..face import engine_status

    biometric = query_one(
        "SELECT * FROM biometric_templates WHERE employee_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
        (employee["id"],),
    )
    return render_template(
        "biometric_enroll.html", employee=employee, biometric=biometric,
        engine=engine_status(), action_url=url_for("employees.biometric", employee_id=employee_id),
        back_url=url_for("employees.detail", employee_id=employee_id), self_service=False,
        page_title="تسجيل قالب الوجه",
    )


@bp.post("/employees/<int:employee_id>/biometric/revoke")
@login_required
@roles_required("admin", "hr")
def biometric_revoke(employee_id: int):
    user = g.user
    employee = get_visible_employee(user, employee_id)
    if not employee:
        abort(404)
    revoke_biometric(employee, user)
    flash("تم إلغاء تفعيل البيانات البيومترية وحذف القالب النشط مع توثيق العملية.", "success")
    return redirect(url_for("employees.detail", employee_id=employee_id))


@bp.route("/employees/import", methods=["GET", "POST"])
@login_required
@roles_required("admin", "hr")
def import_csv():
    user = g.user
    summary = None
    if request.method == "POST":
        file = request.files.get("file")
        if not file or not file.filename:
            flash("يرجى اختيار ملف CSV.", "danger")
            return redirect(url_for("employees.import_csv"))
        raw = file.read()
        text = None
        for encoding in ("utf-8-sig", "utf-8", "cp1256"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            flash("تعذر قراءة الملف. استخدم ترميز UTF-8.", "danger")
            return redirect(url_for("employees.import_csv"))
        reader = csv.DictReader(io.StringIO(text))
        headers = {h.strip() for h in (reader.fieldnames or [])}
        if not {"employee_no", "full_name"}.issubset(headers):
            flash("الملف يجب أن يحتوي على العمودين employee_no و full_name على الأقل.", "danger")
            return redirect(url_for("employees.import_csv"))
        imported, errors = 0, []
        for index, row in enumerate(reader, start=2):
            no = (row.get("employee_no") or "").strip()
            name = (row.get("full_name") or "").strip()
            if not no or not name:
                errors.append(f"السطر {index}: رقم الموظف والاسم مطلوبان.")
                continue
            if query_one("SELECT id FROM employees WHERE company_id = ? AND employee_no = ?", (user["company_id"], no)):
                errors.append(f"السطر {index}: الرقم {no} مستخدم مسبقاً.")
                continue
            branch_name = (row.get("branch") or "").strip()
            branch = query_one(
                "SELECT * FROM branches WHERE company_id = ? AND name = ?", (user["company_id"], branch_name)
            ) if branch_name else query_one("SELECT * FROM branches WHERE company_id = ? ORDER BY id LIMIT 1", (user["company_id"],))
            if not branch:
                errors.append(f"السطر {index}: الفرع غير موجود ({branch_name}).")
                continue
            dept_name = (row.get("department") or "").strip()
            department = query_one(
                "SELECT * FROM departments WHERE company_id = ? AND branch_id = ? AND name = ?",
                (user["company_id"], branch["id"], dept_name),
            ) if dept_name else None
            if dept_name and not department:
                errors.append(f"السطر {index}: القسم غير موجود ({dept_name}).")
                continue
            emp_id = insert(
                """INSERT INTO employees
                   (company_id, branch_id, department_id, employee_no, full_name, phone, email,
                    job_title, hire_date, status, employment_type, face_consent)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, 0)""",
                (user["company_id"], branch["id"], department["id"] if department else None,
                 no, name, (row.get("phone") or "").strip(), (row.get("email") or "").strip(),
                 (row.get("job_title") or "").strip(), (row.get("hire_date") or "").strip() or None,
                 (row.get("employment_type") or "full").strip()),
            )
            schedule_name = (row.get("schedule") or "").strip()
            schedule = query_one(
                "SELECT * FROM work_schedules WHERE company_id = ? AND name = ?",
                (user["company_id"], schedule_name),
            ) if schedule_name else query_one(
                "SELECT * FROM work_schedules WHERE company_id = ? AND active = 1 ORDER BY id LIMIT 1",
                (user["company_id"],),
            )
            if schedule:
                execute(
                    """INSERT INTO employee_shift_assignments
                       (company_id, employee_id, schedule_id, effective_from, created_by)
                       VALUES (?, ?, ?, ?, ?)""",
                    (user["company_id"], emp_id, schedule["id"], today().isoformat(), user["id"]),
                )
            imported += 1
        audit(user["company_id"], user, "employee.import", "employee", None,
              new={"imported": imported, "errors": len(errors)})
        summary = {"imported": imported, "errors": errors}
        flash(f"تم استيراد {imported} موظفاً." + (f" مع {len(errors)} خطأ." if errors else ""),
              "success" if not errors else "warning")
    return render_template("employee_import.html", summary=summary, page_title="استيراد الموظفين")


@bp.get("/employees/export.csv")
@login_required
def export_csv():
    user = g.user
    if user["role"] == "employee":
        abort(403)
    employees = scoped_employees(user, include_archived=True)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["employee_no", "full_name", "branch", "department", "job_title",
                     "hire_date", "status", "employment_type", "phone", "email"])
    for e in employees:
        writer.writerow([e["employee_no"], e["full_name"], e["branch_name"], e["department_name"] or "",
                         e["job_title"] or "", e["hire_date"] or "", e["status"],
                         e["employment_type"], e["phone"] or "", e["email"] or ""])
    data = io.BytesIO(("\ufeff" + output.getvalue()).encode("utf-8"))
    data.seek(0)
    audit(user["company_id"], user, "employee.export", "employee", None,
          new={"rows": len(employees)})
    return send_file(data, mimetype="text/csv; charset=utf-8", as_attachment=True,
                     download_name=f"employees-{today().isoformat()}.csv")
