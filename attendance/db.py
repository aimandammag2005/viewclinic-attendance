from __future__ import annotations

import sqlite3
from pathlib import Path

import click
from flask import current_app, g
from flask.cli import with_appcontext

DEFAULT_SETTINGS = {
    "duplicate_window_minutes": "3",
    "face_enabled": "1",
    "face_require_liveness": "1",
    "fallback_methods": "pin,manual",
    "auto_deduct_break": "1",
    "late_alert_after_minutes": "30",
    "overtime_requires_approval": "1",
    "biometric_retention_days": "365",
    "company_display_name": "",
}


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        db_path = Path(current_app.config["DATABASE"])
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def query(sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
    return get_db().execute(sql, params).fetchall()


def query_one(sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
    return get_db().execute(sql, params).fetchone()


def execute(sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
    db = get_db()
    cur = db.execute(sql, params)
    db.commit()
    return cur


def insert(sql: str, params: tuple | list = ()) -> int:
    return execute(sql, params).lastrowid


def init_db() -> None:
    db = get_db()
    schema_path = Path(__file__).with_name("schema.sql")
    db.executescript(schema_path.read_text(encoding="utf-8"))
    # ترحيل خفيف لقواعد البيانات القائمة: إضافة أعمدة بصمة الوجه إن لم تكن موجودة.
    columns = {row["name"] for row in db.execute("PRAGMA table_info(biometric_templates)").fetchall()}
    if "embedding" not in columns:
        db.execute("ALTER TABLE biometric_templates ADD COLUMN embedding TEXT")
    if "model" not in columns:
        db.execute("ALTER TABLE biometric_templates ADD COLUMN model TEXT")
    # القوالب القديمة (التجريبية) لا تحتوي بصمة صالحة، فنوقفها بدل استخدامها خطأً.
    db.execute(
        """UPDATE biometric_templates
           SET active = 0, revoked_at = COALESCE(revoked_at, datetime('now','localtime'))
           WHERE active = 1 AND (embedding IS NULL OR embedding = '')"""
    )
    db.commit()


def get_settings(company_id: int) -> dict[str, str]:
    settings = dict(DEFAULT_SETTINGS)
    for row in query("SELECT key, value FROM company_settings WHERE company_id = ?", (company_id,)):
        settings[row["key"]] = row["value"]
    return settings


def get_setting(company_id: int, key: str, default: str | None = None) -> str:
    settings = get_settings(company_id)
    return settings.get(key, default if default is not None else "")


def set_setting(company_id: int, key: str, value: str) -> None:
    execute(
        """
        INSERT INTO company_settings (company_id, key, value) VALUES (?, ?, ?)
        ON CONFLICT(company_id, key) DO UPDATE SET value = excluded.value
        """,
        (company_id, key, value),
    )


@click.command("init-db")
@with_appcontext
def init_db_command() -> None:
    """إنشاء الجداول وحساب المدير الأولي إن كانت القاعدة جديدة (بدون حذف تلقائي)."""
    init_db()
    from .bootstrap import ensure_initial_data

    ensure_initial_data()
    click.echo("تم تهيئة قاعدة البيانات.")


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)
    from .bootstrap import purge_demo_command

    app.cli.add_command(purge_demo_command)
