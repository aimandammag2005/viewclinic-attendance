from __future__ import annotations

import os
import secrets
from pathlib import Path

import click
from flask import Flask, g, render_template

from . import db as db_module
from .utils import (
    ROLE_LABELS, SOURCE_LABELS, STATUS_LABELS, STATUS_TONES, METHOD_LABELS,
    day_name, fmt_date, fmt_dt, fmt_hours, fmt_minutes, fmt_short_date, fmt_time,
    initials, workdays_labels, today,
)


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    instance_path = Path(app.instance_path)
    instance_path.mkdir(parents=True, exist_ok=True)

    secret_file = instance_path / "secret_key"
    if not secret_file.exists():
        secret_file.write_text(secrets.token_hex(32), encoding="utf-8")

    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY") or secret_file.read_text(encoding="utf-8").strip(),
        DATABASE=os.environ.get("ATTENDANCE_DB") or str(instance_path / "attendance.db"),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
        MAX_CONTENT_LENGTH=8 * 1024 * 1024,
        MAX_FORM_MEMORY_SIZE=8 * 1024 * 1024,
        BRAND_NAME=os.environ.get("BRAND_NAME", "View Clinic | ڤيو كلينك"),
        BRAND_TAGLINE=os.environ.get("BRAND_TAGLINE", "حضورك إدارة واحترافية بكل سهولة"),
    )
    if test_config:
        app.config.update(test_config)

    # عند النشر خلف Caddy/Nginx مع HTTPS، فعّل TRUST_PROXY=1 حتى تعرف
    # الجلسات والروابط أن الطلب وصل عبر https والدومين الصحيح.
    if os.environ.get("TRUST_PROXY") == "1":
        from werkzeug.middleware.proxy_fix import ProxyFix

        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

    db_module.init_app(app)

    with app.app_context():
        db_module.init_db()
        # قاعدة البيانات الجديدة تُهيَّأ بحساب المدير فقط (بدون أي بيانات تجريبية).
        # لا تُحذف البيانات القائمة تلقائياً؛ الحذف التجريبي يحتاج ALLOW_DEMO_RESET=1
        # أو الأمر اليدوي: flask --app app purge-demo
        if app.config.get("BOOTSTRAP_ADMIN", True):
            from .bootstrap import ensure_initial_data

            ensure_initial_data()

    from .blueprints import (
        admin, attendance, auth, corrections, dashboard, employees, leaves,
        notifications, overtime, reports, schedules,
    )
    auth.init_app(app)
    app.register_blueprint(dashboard.bp)
    app.register_blueprint(employees.bp)
    app.register_blueprint(attendance.bp)
    app.register_blueprint(schedules.bp)
    app.register_blueprint(leaves.bp)
    app.register_blueprint(corrections.bp)
    app.register_blueprint(overtime.bp)
    app.register_blueprint(reports.bp)
    app.register_blueprint(admin.bp)
    app.register_blueprint(notifications.bp)

    # فلاتر العرض
    app.jinja_env.filters.update({
        "ar_date": fmt_date,
        "short_date": fmt_short_date,
        "time": fmt_time,
        "datetime": fmt_dt,
        "minutes": fmt_minutes,
        "hours": fmt_hours,
        "day_name": day_name,
        "status_label": lambda s: STATUS_LABELS.get(s, s or "—"),
        "status_tone": lambda s: STATUS_TONES.get(s, "muted"),
        "role_label": lambda r: ROLE_LABELS.get(r, r or "—"),
        "method_label": lambda m: METHOD_LABELS.get(m, m or "—"),
        "source_label": lambda s: SOURCE_LABELS.get(s, s or "—"),
        "workdays_labels": workdays_labels,
        "initials": initials,
    })

    @app.context_processor
    def inject_globals():
        user = g.get("user")
        unread = 0
        settings = {}
        if user:
            from .services import unread_notifications_count
            from .db import get_settings

            unread = unread_notifications_count(user)
            settings = get_settings(user["company_id"])
        return {
            "brand_name": app.config["BRAND_NAME"],
            "brand_tagline": app.config["BRAND_TAGLINE"],
            "unread_notifications": unread,
            "app_settings": settings,
            "today_date": fmt_date(today()),
            "today_iso": today().isoformat(),
        }

    @app.errorhandler(400)
    def bad_request(err):
        return render_template("error.html", code=400, title="طلب غير صالح",
                               message=getattr(err, "description", "تعذر تنفيذ الطلب.")), 400

    @app.errorhandler(403)
    def forbidden(err):
        return render_template("error.html", code=403, title="لا تملك الصلاحية",
                               message="هذه الصفحة أو العملية خارج نطاق صلاحياتك."), 403

    @app.errorhandler(404)
    def not_found(err):
        return render_template("error.html", code=404, title="الصفحة غير موجودة",
                               message="تأكد من الرابط أو ارجع إلى لوحة التحكم."), 404

    @app.errorhandler(413)
    def too_large(err):
        return render_template("error.html", code=413, title="الملف كبير جداً",
                               message="الحد الأقصى لحجم الملف هو 8 ميجابايت."), 413

    @app.route("/health")
    def health():
        return {"status": "ok", "brand": app.config["BRAND_NAME"]}

    @app.cli.command("download-models")
    @click.option("--force", is_flag=True, help="إعادة التنزيل حتى لو كانت الملفات موجودة.")
    def download_models_command(force: bool):
        """تنزيل ملفات نموذج التعرف على الوجه (YuNet + SFace)."""
        from .face import FaceError, download_models

        try:
            for message in download_models(force=force):
                click.echo(message)
        except FaceError as exc:
            raise click.ClickException(str(exc)) from exc

    return app
