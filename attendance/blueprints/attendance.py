from __future__ import annotations

import csv
import io
from collections import defaultdict, deque
from datetime import datetime, timedelta

from flask import (
    Blueprint, abort, flash, g, redirect, render_template, request, send_file, session, url_for,
)
from werkzeug.security import check_password_hash

from ..db import execute, query, query_one
from ..permissions import has_perm, login_required
from ..services import (
    audit, can_access_employee, check_punch, compute_summary, employee_schedule,
    enroll_biometric, get_visible_employee, leave_balance_summary,
    monthly_employee_stats, record_punch, resolve_work_date, scoped_employees,
    summary_for, verify_face,
)
from ..utils import (
    combine, fmt_minutes, month_bounds, now, now_str, parse_date, safe_int, today, today_str,
)

bp = Blueprint("attendance", __name__)

_kiosk_attempts: dict[str, deque] = defaultdict(deque)
KIOSK_MAX_ATTEMPTS = 12


def _parse_datetime_field(date_value: str, time_value: str) -> datetime | None:
    d = parse_date(date_value)
    if not d or not time_value:
        return None
    try:
        return combine(d, time_value)
    except (ValueError, TypeError):
        return None


def _device_from_request() -> dict | None:
    code = request.args.get("device") or request.form.get("device_code")
    if not code:
        return None
    row = query_one(
        """SELECT d.*, b.name AS branch_name, c.name AS company_name
           FROM devices d JOIN companies c ON c.id = d.company_id
           LEFT JOIN branches b ON b.id = d.branch_id
           WHERE d.code = ? AND d.active = 1""",
        (code.strip(),),
    )
    return dict(row) if row else None


@bp.get("/attendance")
@login_required
def index():
    user = g.user
    if user["role"] == "employee":
        return redirect(url_for("attendance.me"))
    d = parse_date(request.args.get("date"), today())
    branch_id = safe_int(request.args.get("branch"))
    department_id = safe_int(request.args.get("department"))
    status = request.args.get("status", "")
    q = request.args.get("q", "").strip()
    employees = scoped_employees(user)
    if q:
        needle = q.lower()
        employees = [e for e in employees if needle in e["full_name"].lower()
                     or needle in (e["employee_no"] or "").lower()]
    if branch_id:
        employees = [e for e in employees if e["branch_id"] == branch_id]
    if department_id:
        employees = [e for e in employees if e["department_id"] == department_id]
    rows = []
    for employee in employees:
        s = summary_for(employee, d, persist=True)
        s["employee_name"] = employee["full_name"]
        s["employee_no"] = employee["employee_no"]
        s["branch_name"] = employee["branch_name"]
        s["department_name"] = employee["department_name"]
        s["job_title"] = employee["job_title"]
        if status and s["status"] != status:
            continue
        rows.append(s)
    counts = defaultdict(int)
    for row in rows:
        counts[row["status"]] += 1
    return render_template(
        "attendance.html", rows=rows, d=d, counts=counts,
        branches=query("SELECT * FROM branches WHERE company_id = ? ORDER BY name", (user["company_id"],)),
        departments=query("SELECT * FROM departments WHERE company_id = ? ORDER BY name", (user["company_id"],)),
        branch_id=branch_id, department_id=department_id, status=status, q=q,
        page_title="سجل الحضور اليومي",
    )


@bp.get("/attendance/me")
@login_required
def me():
    user = g.user
    if not user.get("employee_id"):
        flash("حسابك غير مرتبط بملف موظف. راجع الموارد البشرية.", "warning")
        return redirect(url_for("dashboard.index"))
    employee = get_visible_employee(user, user["employee_id"])
    if not employee:
        abort(404)
    summary = summary_for(employee, today(), persist=True)
    events = query(
        "SELECT * FROM attendance_events WHERE employee_id = ? ORDER BY event_time DESC, id DESC LIMIT 12",
        (employee["id"],),
    )
    start, end = month_bounds()
    stats = monthly_employee_stats(user, start, end)[0]
    balances = leave_balance_summary(employee)
    biometric = query_one(
        "SELECT * FROM biometric_templates WHERE employee_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
        (employee["id"],),
    )
    from ..db import get_settings
    from ..face import engine_status

    settings = get_settings(user["company_id"])
    recent_days = [summary_for(employee, today() - timedelta(days=i), persist=False) for i in range(1, 8)]
    return render_template(
        "attendance_me.html", employee=employee, summary=summary, events=events,
        stats=stats, balances=balances, biometric=biometric, settings=settings,
        face_ready=bool(biometric and biometric["embedding"]), engine=engine_status(),
        recent_days=recent_days, month_start=start, month_end=end,
        page_title="تسجيل الحضور والانصراف",
    )


@bp.post("/attendance/check-in")
@login_required
def check_in():
    return _self_punch("in")


@bp.post("/attendance/check-out")
@login_required
def check_out():
    return _self_punch("out")


def _self_punch(event_type: str):
    user = g.user
    if not user.get("employee_id"):
        flash("حسابك غير مرتبط بملف موظف.", "danger")
        return redirect(url_for("dashboard.index"))
    employee = get_visible_employee(user, user["employee_id"])
    if not employee:
        abort(404)
    method = request.form.get("method", "web")
    score = None
    status = "verified"
    frame_hash = request.form.get("frame_hash", "")
    if method == "face":
        ok, message, score = verify_face(
            employee, request.form.get("face_frames", ""), frame_hash
        )
        if not ok:
            audit(user["company_id"], user, "attendance.face_failed", "employee", employee["id"],
                  new={"reason": message})
            flash(message + " يمكنك استخدام زر «التسجيل عبر الحساب» كمسار بديل.", "danger")
            return redirect(url_for("attendance.me"))
        status = "verified"
    elif method not in {"web", "pin"}:
        method = "web"
    ok, message, event_id = record_punch(
        employee, event_type, source="face" if method == "face" else "web",
        method=method, user=user, score=score, verification_status=status,
        client_time=request.form.get("client_time"), ip=request.remote_addr,
    )
    flash(message, "success" if ok else "warning")
    return redirect(url_for("attendance.me"))


@bp.route("/attendance/face", methods=["GET", "POST"])
@login_required
def face_enroll():
    """تسجيل الموظف لقالب وجهه بنفسه بعد الموافقة الصريحة."""
    user = g.user
    if not user.get("employee_id"):
        flash("حسابك غير مرتبط بملف موظف. راجع الموارد البشرية.", "warning")
        return redirect(url_for("dashboard.index"))
    employee = get_visible_employee(user, user["employee_id"])
    if not employee:
        abort(404)
    if request.method == "POST":
        ok, message = enroll_biometric(
            employee, user, request.form.get("consent") == "1",
            frames=request.form.get("face_frames", ""),
        )
        flash(message, "success" if ok else "danger")
        return redirect(url_for("attendance.me"))
    from ..face import engine_status

    biometric = query_one(
        "SELECT * FROM biometric_templates WHERE employee_id = ? AND active = 1 ORDER BY id DESC LIMIT 1",
        (employee["id"],),
    )
    return render_template(
        "biometric_enroll.html", employee=employee, biometric=biometric,
        engine=engine_status(), action_url=url_for("attendance.face_enroll"),
        back_url=url_for("attendance.me"), self_service=True,
        page_title="تسجيل قالب الوجه",
    )


@bp.get("/attendance/manual")
@login_required
def manual():
    user = g.user
    if user["role"] not in {"admin", "hr", "manager"}:
        abort(403)
    employees = scoped_employees(user)
    d = parse_date(request.args.get("date"), today())
    rows = query(
        """SELECT ev.*, e.full_name, e.employee_no
           FROM attendance_events ev JOIN employees e ON e.id = ev.employee_id
           WHERE ev.company_id = ? AND substr(ev.event_time, 1, 10) = ?
           ORDER BY ev.event_time DESC LIMIT 100""",
        (user["company_id"], d.isoformat()),
    )
    return render_template("attendance_manual.html", employees=employees, rows=rows, d=d,
                           page_title="إدخال حضور يدوي")


@bp.post("/attendance/manual")
@login_required
def manual_create():
    user = g.user
    if user["role"] not in {"admin", "hr", "manager"}:
        abort(403)
    employee = get_visible_employee(user, safe_int(request.form.get("employee_id")))
    if not employee:
        flash("الموظف غير موجود أو خارج نطاقك.", "danger")
        return redirect(url_for("attendance.manual"))
    event_type = request.form.get("event_type")
    if event_type not in {"in", "out"}:
        flash("نوع العملية غير صالح.", "danger")
        return redirect(url_for("attendance.manual"))
    at = _parse_datetime_field(request.form.get("date", ""), request.form.get("time", ""))
    if not at:
        flash("التاريخ والوقت مطلوبان.", "danger")
        return redirect(url_for("attendance.manual"))
    if at > now() + timedelta(minutes=5):
        flash("لا يمكن تسجيل وقت في المستقبل.", "danger")
        return redirect(url_for("attendance.manual"))
    note = request.form.get("reason", "").strip()
    if not note:
        flash("سبب الإدخال اليدوي مطلوب للتوثيق.", "danger")
        return redirect(url_for("attendance.manual"))
    ok, message, event_id = record_punch(
        employee, event_type, source="manual", method="manual", user=user,
        verification_status="manual", note=note, ip=request.remote_addr, at=at,
        allow_repeat=True,
    )
    flash(message, "success" if ok else "warning")
    return redirect(url_for("attendance.manual", date=at.date().isoformat()))


@bp.get("/attendance/events")
@login_required
def events():
    user = g.user
    if user["role"] == "employee":
        abort(403)
    from_date = parse_date(request.args.get("from"), today() - timedelta(days=7))
    to_date = parse_date(request.args.get("to"), today())
    q = request.args.get("q", "").strip()
    employee_id = safe_int(request.args.get("employee"))
    sql = """SELECT ev.*, e.full_name, e.employee_no, b.name AS branch_name
             FROM attendance_events ev JOIN employees e ON e.id = ev.employee_id
             LEFT JOIN branches b ON b.id = e.branch_id
             WHERE ev.company_id = ? AND substr(ev.event_time,1,10) BETWEEN ? AND ?"""
    params: list = [user["company_id"], from_date.isoformat(), to_date.isoformat()]
    if user["role"] == "manager":
        sql += " AND e.branch_id = ?"
        params.append(user["branch_id"])
        if user.get("department_id"):
            sql += " AND e.department_id = ?"
            params.append(user["department_id"])
    if employee_id:
        sql += " AND ev.employee_id = ?"
        params.append(employee_id)
    if q:
        sql += " AND (e.full_name LIKE ? OR e.employee_no LIKE ?)"
        params.extend([f"%{q}%", f"%{q}%"])
    sql += " ORDER BY ev.event_time DESC, ev.id DESC LIMIT 500"
    rows = query(sql, params)
    return render_template(
        "attendance_events.html", rows=rows, from_date=from_date, to_date=to_date, q=q,
        employees=scoped_employees(user),
        page_title="سجل عمليات الحضور",
    )


@bp.post("/attendance/recompute")
@login_required
def recompute():
    user = g.user
    if user["role"] not in {"admin", "hr"}:
        abort(403)
    d = parse_date(request.form.get("date"), today())
    employees = scoped_employees(user)
    for employee in employees:
        compute_summary(employee, d, persist=True)
    audit(user["company_id"], user, "attendance.recompute", "summary", d.isoformat(),
          new={"employees": len(employees)})
    flash(f"تم إعادة احتساب ملخصات {len(employees)} موظفاً ليوم {d.isoformat()}.", "success")
    return redirect(url_for("attendance.index", date=d.isoformat()))


@bp.get("/attendance/export.csv")
@login_required
def export_csv():
    user = g.user
    if user["role"] == "employee":
        abort(403)
    d = parse_date(request.args.get("date"), today())
    branch_id = safe_int(request.args.get("branch"))
    department_id = safe_int(request.args.get("department"))
    employees = scoped_employees(user)
    if branch_id:
        employees = [e for e in employees if e["branch_id"] == branch_id]
    if department_id:
        employees = [e for e in employees if e["department_id"] == department_id]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["التاريخ", "رقم الموظف", "الموظف", "الفرع", "القسم", "الحالة",
                     "أول حضور", "آخر انصراف", "ساعات العمل", "دقائق التأخير",
                     "دقائق الانصراف المبكر", "دقائق الإضافي", "ملاحظات"])
    for employee in employees:
        s = summary_for(employee, d, persist=False)
        writer.writerow([
            d.isoformat(), employee["employee_no"], employee["full_name"], employee["branch_name"],
            employee["department_name"] or "", s["status"], s["first_in"] or "", s["last_out"] or "",
            f"{s['worked_minutes']/60:.2f}", s["late_minutes"], s["early_leave_minutes"],
            s["overtime_minutes"], s["note"],
        ])
    data = io.BytesIO(("\ufeff" + output.getvalue()).encode("utf-8"))
    data.seek(0)
    audit(user["company_id"], user, "attendance.export", "attendance", d.isoformat(),
          new={"rows": len(employees)})
    return send_file(data, mimetype="text/csv; charset=utf-8", as_attachment=True,
                     download_name=f"attendance-{d.isoformat()}.csv")


@bp.route("/kiosk", methods=["GET", "POST"])
def kiosk():
    device = _device_from_request()
    message = None
    message_kind = "info"
    if request.method == "POST":
        if not device:
            flash("جهاز الحضور غير مسجل أو غير مفعّل.", "danger")
            return redirect(url_for("attendance.kiosk"))
        employee_no = request.form.get("employee_no", "").strip()
        pin = request.form.get("pin", "").strip()
        event_type = request.form.get("event_type", "in")
        method = request.form.get("method", "pin")
        key = f"{device['id']}|{employee_no}|{request.remote_addr}"
        attempts = _kiosk_attempts[key]
        cutoff = datetime.now() - timedelta(minutes=10)
        while attempts and attempts[0] < cutoff:
            attempts.popleft()
        if len(attempts) >= KIOSK_MAX_ATTEMPTS:
            flash("تم إيقاف المحاولات مؤقتاً على هذا الجهاز. حاول بعد 10 دقائق.", "danger")
            return redirect(url_for("attendance.kiosk", device=device["code"]))
        employee = query_one(
            "SELECT * FROM employees WHERE company_id = ? AND employee_no = ? AND status = 'active'",
            (device["company_id"], employee_no),
        )
        if not employee:
            attempts.append(datetime.now())
            flash("رقم الموظف غير موجود في هذه الشركة.", "danger")
            return redirect(url_for("attendance.kiosk", device=device["code"]))
        employee = dict(employee)
        if not employee["pin_hash"] or not check_password_hash(employee["pin_hash"], pin):
            attempts.append(datetime.now())
            audit(device["company_id"], None, "kiosk.pin_failed", "device", device["id"],
                  new={"employee_no": employee_no}, ip=request.remote_addr)
            flash("رمز PIN غير صحيح. استخدم المسار البديل أو راجع الموارد البشرية.", "danger")
            return redirect(url_for("attendance.kiosk", device=device["code"]))
        _kiosk_attempts.pop(key, None)
        score = None
        verification = "verified"
        if method == "face":
            ok, msg, score = verify_face(
                employee, request.form.get("face_frames", ""), request.form.get("frame_hash", "")
            )
            if not ok:
                audit(device["company_id"], None, "kiosk.face_failed", "employee", employee["id"],
                      new={"reason": msg}, ip=request.remote_addr)
                flash(msg + " استخدم رمز PIN كمسار بديل.", "danger")
                return redirect(url_for("attendance.kiosk", device=device["code"]))
        ok, msg, event_id = record_punch(
            employee, event_type, source="kiosk", method=method, device_id=device["id"],
            client_time=request.form.get("client_time"), score=score,
            verification_status=verification,
            note=f"جهاز: {device['name']}", ip=request.remote_addr,
        )
        message, message_kind = msg, "success" if ok else "warning"
        flash(message, message_kind)
        return redirect(url_for("attendance.kiosk", device=device["code"]))
    recent = []
    employees = []
    if device:
        recent = query(
            """SELECT ev.*, e.full_name, e.employee_no FROM attendance_events ev
               JOIN employees e ON e.id = ev.employee_id
               WHERE ev.device_id = ? ORDER BY ev.event_time DESC LIMIT 8""",
            (device["id"],),
        )
    return render_template("kiosk.html", device=device, recent=recent, message=message,
                           branches=None, page_title="جهاز تسجيل الحضور")
