"""تهيئة أولية نظيفة لقاعدة البيانات: الشركة + الفرع الرئيسي + حساب المدير فقط.

لا تُنشأ أي بيانات تجريبية (موظفون، أجهزة، حضور، إجازات...). تُستدعى هذه
التهيئة تلقائياً عند أول تشغيل فقط، أي عندما تكون قاعدة البيانات بلا شركات.
"""

from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

import click
from flask import current_app
from flask.cli import with_appcontext
from werkzeug.security import generate_password_hash

from .db import get_db, insert, set_setting

COMPANY_NAME = "View Clinic | ڤيو كلينك"
COMPANY_TIMEZONE = "Asia/Riyadh"
BRANCH_NAME = "الفرع الرئيسي"
ADMIN_USERNAME = "viewadmin"
ADMIN_FULL_NAME = "هشام بن خالد المقرن"
ADMIN_PASSWORD_ENV = "VIEWCLINIC_ADMIN_PASSWORD"
MIN_ADMIN_PASSWORD_LENGTH = 12
INITIAL_PASSWORD_FILENAME = "initial_admin_password.txt"
# لا يُسمح بحذف البيانات التجريبية القديمة تلقائياً عند بدء التشغيل إلا بهذا المتغير.
DEMO_RESET_ENV = "ALLOW_DEMO_RESET"


def _print(message: str) -> None:
    """طباعة آمنة حتى لو كان ترميز الطرفية لا يدعم بعض الحروف العربية."""
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        encoding = sys.stdout.encoding or "utf-8"
        safe = message.encode(encoding, errors="replace").decode(encoding, errors="replace")
        print(safe, flush=True)


def _resolve_admin_password(instance_path: Path) -> tuple[str, bool]:
    """يعيد (كلمة المرور، هل تم توليدها تلقائياً؟).

    الأولوية لمتغير البيئة VIEWCLINIC_ADMIN_PASSWORD، وإن لم يوجد تُولَّد كلمة
    مرور قوية عشوائية وتُحفظ في instance/initial_admin_password.txt.
    """
    password = os.environ.get(ADMIN_PASSWORD_ENV, "")
    if password:
        if len(password) < MIN_ADMIN_PASSWORD_LENGTH:
            raise RuntimeError(
                f"كلمة المرور في {ADMIN_PASSWORD_ENV} يجب أن تكون "
                f"{MIN_ADMIN_PASSWORD_LENGTH} حرفاً على الأقل."
            )
        return password, False

    password = secrets.token_urlsafe(12)
    password_file = instance_path / INITIAL_PASSWORD_FILENAME
    password_file.write_text(
        "اسم المستخدم: {username}\nكلمة المرور المؤقتة: {password}\n".format(
            username=ADMIN_USERNAME, password=password
        ),
        encoding="utf-8",
    )
    return password, True


LEGACY_DEMO_USERNAMES = ("admin", "hr", "manager", "employee", "auditor")


def _is_legacy_demo_database(db) -> bool:
    """يكتشف قواعد البيانات القديمة التي بُذرت ببيانات تجريبية."""
    seed_row = db.execute(
        "SELECT COUNT(*) AS n FROM audit_logs WHERE action = 'seed' AND entity = 'database'"
    ).fetchone()
    if seed_row and seed_row["n"]:
        return True
    usernames = {row["username"] for row in db.execute("SELECT username FROM users").fetchall()}
    return (
        ADMIN_USERNAME not in usernames
        and all(name in usernames for name in LEGACY_DEMO_USERNAMES)
    )


def purge_legacy_demo_data() -> bool:
    """يحذف البيانات القديمة الناتجة عن البذرة التجريبية عند طلبه صراحةً فقط.

    تُستدعى من الأمر اليدوي ``flask purge-demo`` أو عند تعيين
    ``ALLOW_DEMO_RESET=1``، ولا تُستدعى تلقائياً عند بدء التشغيل.
    """
    db = get_db()
    try:
        if not _is_legacy_demo_database(db):
            return False
        tables = [
            row["name"]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        db.commit()
        db.execute("PRAGMA foreign_keys = OFF")
        try:
            for table in tables:
                quoted = '"' + table.replace('"', '""') + '"'
                db.execute(f"DELETE FROM {quoted}")
            has_sequence = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
            ).fetchone()
            if has_sequence:
                db.execute("DELETE FROM sqlite_sequence")
            db.commit()
        finally:
            db.execute("PRAGMA foreign_keys = ON")
    except Exception:
        # لا نعطل بدء التشغيل إذا لم تكن الجداول جاهزة أو كانت القاعدة جديدة.
        return False
    _print("تم اكتشاف بيانات تجريبية قديمة، وتم حذف جميع البيانات التجريبية بالكامل.")
    return True


def ensure_initial_data() -> None:
    """تهيئة قاعدة بيانات فارغة بالمدير فقط، دون حذف أي بيانات قائمة تلقائياً.

    لا تُحذف البيانات التجريبية القديمة إلا عند تعيين ``ALLOW_DEMO_RESET=1``
    صراحةً أو عبر الأمر اليدوي ``flask purge-demo``.
    """
    db = get_db()
    if os.environ.get(DEMO_RESET_ENV, "").strip() == "1":
        purge_legacy_demo_data()
    existing = db.execute("SELECT COUNT(*) AS n FROM companies").fetchone()
    if existing and existing["n"]:
        return

    instance_path = Path(current_app.instance_path)
    password, generated = _resolve_admin_password(instance_path)

    company_id = insert(
        "INSERT INTO companies (name, timezone) VALUES (?, ?)",
        (COMPANY_NAME, COMPANY_TIMEZONE),
    )
    set_setting(company_id, "company_display_name", COMPANY_NAME)
    branch_id = insert(
        "INSERT INTO branches (company_id, name, timezone) VALUES (?, ?, ?)",
        (company_id, BRANCH_NAME, COMPANY_TIMEZONE),
    )
    insert(
        """INSERT INTO users
           (company_id, branch_id, username, password_hash, full_name, role, active)
           VALUES (?, ?, ?, ?, ?, 'admin', 1)""",
        (
            company_id,
            branch_id,
            ADMIN_USERNAME,
            generate_password_hash(password),
            ADMIN_FULL_NAME,
        ),
    )

    if generated:
        password_file = instance_path / INITIAL_PASSWORD_FILENAME
        _print("=" * 72)
        _print("تم إنشاء حساب المدير الأولي (قاعدة البيانات فارغة من أي بيانات تجريبية):")
        _print(f"  الاسم: {ADMIN_FULL_NAME}")
        _print(f"  اسم المستخدم: {ADMIN_USERNAME}")
        _print(f"  كلمة المرور المؤقتة: {password}")
        _print(f"  حُفظت أيضاً في: {password_file}")
        _print("غيّر كلمة المرور من صفحة الملف الشخصي بعد أول دخول، ثم احذف الملف.")
        _print("=" * 72)


@click.command("purge-demo")
@with_appcontext
def purge_demo_command() -> None:
    """حذف البيانات التجريبية القديمة يدوياً وإعادة التهيئة لحساب المدير فقط."""
    if not purge_legacy_demo_data():
        click.echo("لا توجد بيانات تجريبية قديمة للحذف. لم يتم تغيير أي شيء.")
        return
    ensure_initial_data()
    click.echo("تم حذف البيانات التجريبية القديمة وإعادة تهيئة قاعدة البيانات بحساب المدير فقط.")
