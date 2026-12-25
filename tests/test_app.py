from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

DB_PATH = Path(tempfile.gettempdir()) / "attendance_unittest.db"
if DB_PATH.exists():
    DB_PATH.unlink()
os.environ["ATTENDANCE_DB"] = str(DB_PATH)

import cv2
import numpy as np

from attendance import create_app
from attendance.db import execute, insert, query, query_one
from attendance.services import (
    compute_summary, record_punch, resolve_work_date, verify_face,
)

FIXTURES = Path(__file__).parent / "fixtures"


def csrf_from(html: str) -> str | None:
    match = re.search(r'name="_csrf" value="([^"]+)"', html)
    return match.group(1) if match else None


def face_frames(path: Path, shifts=(0, 4, -4)) -> list[str]:
    # imread لا يتعامل مع المسارات العربية على Windows، لذا نفك الترميز من البايتات.
    image = cv2.imdecode(np.frombuffer(path.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise RuntimeError(f"cannot decode fixture: {path}")
    image = cv2.resize(image, (320, 240))  # نفس أبعاد إطارات الكاميرا في المتصفح
    frames = []
    for shift in shifts:
        frame = np.roll(image, shift, axis=1) if shift else image
        ok, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 84])
        if not ok:
            raise RuntimeError("JPEG encode failed")
        frames.append("data:image/jpeg;base64," + base64.b64encode(buffer.tobytes()).decode())
    return frames


class AttendanceAppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # بيانات الاختبار تُزرع هنا فقط (tests/demo_seed.py) وليست جزءاً من التطبيق.
        cls.app = create_app({"TESTING": True, "BOOTSTRAP_ADMIN": False})
        with cls.app.app_context():
            from tests.demo_seed import seed_demo

            seed_demo()

    @classmethod
    def tearDownClass(cls):
        if DB_PATH.exists():
            DB_PATH.unlink()

    # ------------------------------------------------------------------
    # مساعدات
    # ------------------------------------------------------------------
    def login(self, client, username: str, password: str) -> None:
        page = client.get("/login")
        token = csrf_from(page.get_data(as_text=True))
        response = client.post(
            "/login", data={"username": username, "password": password, "_csrf": token}
        )
        self.assertIn(response.status_code, (302, 303), f"login failed for {username}")

    def token_for(self, client, path: str) -> str:
        response = client.get(path)
        self.assertEqual(response.status_code, 200, path)
        token = csrf_from(response.get_data(as_text=True))
        self.assertIsNotNone(token, f"no csrf on {path}")
        return token

    def create_employee(self, client, employee_no: str, name: str | None = None,
                        branch_id: int = 1, department_id: int = 1) -> dict:
        token = self.token_for(client, "/employees/new")
        response = client.post(
            "/employees/new",
            data={
                "employee_no": employee_no,
                "full_name": name or f"موظف اختبار {employee_no}",
                "branch_id": str(branch_id),
                "department_id": str(department_id),
                "schedule_id": "1",
                "job_title": "فني اختبار",
                "hire_date": "2026-01-01",
                "employment_type": "full",
                "pin": "1234",
                "_csrf": token,
            },
        )
        self.assertIn(response.status_code, (302, 303), response.status_code)
        with self.app.app_context():
            row = query_one("SELECT * FROM employees WHERE employee_no = ?", (employee_no,))
        self.assertIsNotNone(row)
        return dict(row)

    def create_user(self, client, employee: dict, username: str, role: str = "employee") -> dict:
        token = self.token_for(client, "/admin/users/new")
        response = client.post(
            "/admin/users/new",
            data={
                "full_name": employee["full_name"],
                "username": username,
                "password": "Test@12345",
                "role": role,
                "branch_id": str(employee["branch_id"]),
                "department_id": str(employee["department_id"] or ""),
                "employee_id": str(employee["id"]),
                "_csrf": token,
            },
        )
        self.assertIn(response.status_code, (302, 303), response.status_code)
        with self.app.app_context():
            row = query_one("SELECT * FROM users WHERE username = ?", (username,))
        self.assertIsNotNone(row)
        return dict(row)

    def enroll_face(self, client, employee: dict, path: Path = FIXTURES / "face_a.jpg") -> None:
        token = self.token_for(client, f"/employees/{employee['id']}/biometric")
        response = client.post(
            f"/employees/{employee['id']}/biometric",
            data={
                "consent": "1",
                "face_frames": json.dumps(face_frames(path)),
                "_csrf": token,
            },
        )
        self.assertIn(response.status_code, (302, 303), response.status_code)

    def kiosk_post(self, client, data: dict):
        token = self.token_for(client, "/kiosk?device=KIOSK-HQ-01")
        return client.post(
            "/kiosk?device=KIOSK-HQ-01",
            data={"_csrf": token, "device_code": "KIOSK-HQ-01", **data},
            follow_redirects=True,
        )

    # ------------------------------------------------------------------
    # 0) قاعدة البيانات الجديدة: نظيفة + المدير هشام بن خالد المقرن
    # ------------------------------------------------------------------
    def test_00_fresh_database_is_clean_with_hisham_as_admin(self):
        env_key = "VIEWCLINIC_ADMIN_PASSWORD"
        previous = os.environ.get(env_key)
        os.environ[env_key] = "FreshAdmin@12345"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_file = Path(tmp) / "fresh.db"
                app = create_app({"TESTING": True, "DATABASE": str(db_file)})
                with app.app_context():
                    companies = query("SELECT * FROM companies")
                    self.assertEqual(len(companies), 1)
                    self.assertEqual(companies[0]["name"], "View Clinic | ڤيو كلينك")

                    branches = query("SELECT * FROM branches")
                    self.assertEqual(len(branches), 1)
                    self.assertEqual(branches[0]["name"], "الفرع الرئيسي")

                    users = query("SELECT username, full_name, role FROM users")
                    self.assertEqual(len(users), 1)
                    self.assertEqual(users[0]["username"], "viewadmin")
                    self.assertEqual(users[0]["full_name"], "هشام بن خالد المقرن")
                    self.assertEqual(users[0]["role"], "admin")

                    for table in (
                        "employees", "departments", "devices", "work_schedules",
                        "leave_types", "leave_requests", "leave_balances",
                        "attendance_events", "attendance_daily_summaries",
                        "holidays", "notifications", "correction_requests",
                        "overtime_requests", "audit_logs",
                    ):
                        count = query_one(f"SELECT COUNT(*) AS c FROM {table}")["c"]
                        self.assertEqual(count, 0, table)

                with app.test_client() as client:
                    html = client.get("/login").get_data(as_text=True)
                    self.assertNotIn("Admin@123", html)
                    self.assertNotIn("data-demo-user", html)
                    self.login(client, "viewadmin", "FreshAdmin@12345")
                    self.assertEqual(client.get("/").status_code, 200)
        finally:
            if previous is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = previous

    def test_00b_legacy_demo_database_not_purged_without_explicit_reset(self):
        env_key = "VIEWCLINIC_ADMIN_PASSWORD"
        reset_key = "ALLOW_DEMO_RESET"
        previous = os.environ.get(env_key)
        previous_reset = os.environ.get(reset_key)
        os.environ[env_key] = "FreshAdmin@12345"
        os.environ.pop(reset_key, None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_file = Path(tmp) / "legacy_demo.db"
                legacy_app = create_app(
                    {"TESTING": True, "BOOTSTRAP_ADMIN": False, "DATABASE": str(db_file)}
                )
                with legacy_app.app_context():
                    from tests.demo_seed import seed_demo

                    seed_demo()
                    self.assertGreater(query_one("SELECT COUNT(*) AS c FROM users")["c"], 1)
                    self.assertGreater(query_one("SELECT COUNT(*) AS c FROM employees")["c"], 0)

                # بدء التشغيل العادي لا يحذف البيانات التجريبية القديمة تلقائياً.
                app = create_app({"TESTING": True, "DATABASE": str(db_file)})
                with app.app_context():
                    self.assertGreater(query_one("SELECT COUNT(*) AS c FROM users")["c"], 1)
                    self.assertGreater(query_one("SELECT COUNT(*) AS c FROM employees")["c"], 0)

                # الحذف يحدث فقط عند تعيين ALLOW_DEMO_RESET=1 صراحةً.
                os.environ[reset_key] = "1"
                app_reset = create_app({"TESTING": True, "DATABASE": str(db_file)})
                with app_reset.app_context():
                    users = query("SELECT username, full_name, role FROM users")
                    self.assertEqual(len(users), 1)
                    self.assertEqual(users[0]["username"], "viewadmin")
                    self.assertEqual(users[0]["full_name"], "هشام بن خالد المقرن")
                    self.assertEqual(users[0]["role"], "admin")
                    self.assertEqual(query_one("SELECT COUNT(*) AS c FROM companies")["c"], 1)
                    for table in (
                        "employees", "departments", "devices", "work_schedules",
                        "leave_types", "leave_requests", "leave_balances",
                        "attendance_events", "attendance_daily_summaries",
                        "attendance_overrides", "attendance_edits", "holidays",
                        "notifications", "correction_requests", "overtime_requests",
                        "audit_logs", "biometric_templates",
                    ):
                        count = query_one(f"SELECT COUNT(*) AS c FROM {table}")["c"]
                        self.assertEqual(count, 0, table)

                with app_reset.test_client() as client:
                    html = client.get("/login").get_data(as_text=True)
                    self.assertNotIn("Admin@123", html)
                    self.assertNotIn("data-demo-user", html)
                    self.assertNotIn("حسابات تجريبية", html)
                    self.login(client, "viewadmin", "FreshAdmin@12345")
                    self.assertEqual(client.get("/").status_code, 200)
        finally:
            if previous is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = previous
            if previous_reset is None:
                os.environ.pop(reset_key, None)
            else:
                os.environ[reset_key] = previous_reset

    def test_00c_manual_purge_demo_cli_command(self):
        env_key = "VIEWCLINIC_ADMIN_PASSWORD"
        reset_key = "ALLOW_DEMO_RESET"
        previous = os.environ.get(env_key)
        previous_reset = os.environ.get(reset_key)
        os.environ[env_key] = "FreshAdmin@12345"
        os.environ.pop(reset_key, None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                db_file = Path(tmp) / "legacy_demo_cli.db"
                legacy_app = create_app(
                    {"TESTING": True, "BOOTSTRAP_ADMIN": False, "DATABASE": str(db_file)}
                )
                with legacy_app.app_context():
                    from tests.demo_seed import seed_demo

                    seed_demo()
                    self.assertGreater(query_one("SELECT COUNT(*) AS c FROM users")["c"], 1)

                app = create_app({"TESTING": True, "DATABASE": str(db_file)})
                with app.app_context():
                    # لا حذف تلقائي قبل الأمر اليدوي.
                    self.assertGreater(query_one("SELECT COUNT(*) AS c FROM users")["c"], 1)

                result = app.test_cli_runner().invoke(args=["purge-demo"])
                self.assertEqual(result.exit_code, 0, result.output)

                with app.app_context():
                    users = query("SELECT username, full_name, role FROM users")
                    self.assertEqual(len(users), 1)
                    self.assertEqual(users[0]["username"], "viewadmin")
                    self.assertEqual(users[0]["full_name"], "هشام بن خالد المقرن")
                    self.assertEqual(query_one("SELECT COUNT(*) AS c FROM companies")["c"], 1)
                    self.assertEqual(query_one("SELECT COUNT(*) AS c FROM employees")["c"], 0)
                    self.assertEqual(query_one("SELECT COUNT(*) AS c FROM attendance_events")["c"], 0)
                    self.assertEqual(query_one("SELECT COUNT(*) AS c FROM audit_logs")["c"], 0)
        finally:
            if previous is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = previous
            if previous_reset is None:
                os.environ.pop(reset_key, None)
            else:
                os.environ[reset_key] = previous_reset

    # ------------------------------------------------------------------
    # 1) الصفحات الأساسية
    # ------------------------------------------------------------------
    def test_01_pages_and_health(self):
        response = self.app.test_client().get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "ok")

        with self.app.test_client() as client:
            self.login(client, "admin", "Admin@123")
            pages = [
                "/", "/attendance", "/attendance/events", "/attendance/manual",
                "/employees", "/employees/new", "/employees/import", "/schedules",
                "/leaves", "/leaves/new", "/corrections", "/corrections/new",
                "/overtime", "/reports", "/reports?type=monthly", "/admin/users",
                "/admin/users/new", "/admin/org", "/admin/holidays", "/admin/devices",
                "/admin/settings", "/admin/audit", "/notifications",
            ]
            for path in pages:
                page = client.get(path)
                self.assertEqual(page.status_code, 200, path)
                self.assertNotIn("Traceback", page.get_data(as_text=True), path)

        with self.app.test_client() as client:
            self.login(client, "employee", "Employee@123")
            self.assertEqual(client.get("/attendance/me").status_code, 200)
            self.assertEqual(client.get("/leaves").status_code, 200)
            self.assertEqual(client.get("/notifications").status_code, 200)

        with self.app.test_client() as client:
            self.login(client, "manager", "Manager@123")
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/attendance").status_code, 200)

    # ------------------------------------------------------------------
    # 2) إنشاء الموظفين والمستخدمين
    # ------------------------------------------------------------------
    def test_02_employee_creation_and_validation(self):
        with self.app.test_client() as client:
            self.login(client, "admin", "Admin@123")
            employee = self.create_employee(client, "TEST-100", "موظف إنشاء الاختبار")
            self.assertEqual(employee["full_name"], "موظف إنشاء الاختبار")
            self.assertEqual(employee["pin_hash"] is not None, True)

            token = self.token_for(client, "/employees/new")
            duplicate = client.post(
                "/employees/new",
                data={"employee_no": "TEST-100", "full_name": "مكرر", "branch_id": "1", "_csrf": token},
            )
            self.assertEqual(duplicate.status_code, 400)

            token = self.token_for(client, "/employees/new")
            missing = client.post(
                "/employees/new",
                data={"employee_no": "", "full_name": "", "branch_id": "1", "_csrf": token},
            )
            self.assertEqual(missing.status_code, 400)

            user = self.create_user(client, employee, "test_employee_100")
            self.assertEqual(user["employee_id"], employee["id"])

    # ------------------------------------------------------------------
    # 3) الكيوسك و PIN ومنع التكرار
    # ------------------------------------------------------------------
    def test_03_kiosk_pin_and_duplicate(self):
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            employee = self.create_employee(admin, "TEST-110", "موظف كيوسك")

        with self.app.test_client() as kiosk:
            response = self.kiosk_post(
                kiosk, {"employee_no": "TEST-110", "pin": "1234", "event_type": "in", "method": "pin"}
            )
            self.assertEqual(response.status_code, 200)
            with self.app.app_context():
                count = query_one(
                    "SELECT COUNT(*) AS c FROM attendance_events WHERE employee_id = ? AND event_type = 'in'",
                    (employee["id"],),
                )["c"]
            self.assertEqual(count, 1)

            self.kiosk_post(
                kiosk, {"employee_no": "TEST-110", "pin": "1234", "event_type": "in", "method": "pin"}
            )
            with self.app.app_context():
                count = query_one(
                    "SELECT COUNT(*) AS c FROM attendance_events WHERE employee_id = ? AND event_type = 'in'",
                    (employee["id"],),
                )["c"]
            self.assertEqual(count, 1, "duplicate check-in must be blocked")

            self.kiosk_post(
                kiosk, {"employee_no": "TEST-110", "pin": "9999", "event_type": "out", "method": "pin"}
            )
            with self.app.app_context():
                count = query_one(
                    "SELECT COUNT(*) AS c FROM attendance_events WHERE employee_id = ? AND event_type = 'out'",
                    (employee["id"],),
                )["c"]
            self.assertEqual(count, 0, "wrong PIN must be rejected")

            self.kiosk_post(
                kiosk, {"employee_no": "TEST-110", "pin": "1234", "event_type": "out", "method": "pin"}
            )
            with self.app.app_context():
                count = query_one(
                    "SELECT COUNT(*) AS c FROM attendance_events WHERE employee_id = ? AND event_type = 'out'",
                    (employee["id"],),
                )["c"]
            self.assertEqual(count, 1)

    # ------------------------------------------------------------------
    # 4) تسجيل الوجه الفعلي والتحقق
    # ------------------------------------------------------------------
    def test_04_face_enrollment_and_kiosk_verification(self):
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            employee = self.create_employee(admin, "TEST-120", "موظف تعرف الوجه")
            self.enroll_face(admin, employee)

            with self.app.app_context():
                template = query_one(
                    "SELECT * FROM biometric_templates WHERE employee_id = ? AND active = 1",
                    (employee["id"],),
                )
                self.assertIsNotNone(template)
                self.assertEqual(template["model"], "sface-2021dec")
                self.assertTrue(template["embedding"])
                self.assertEqual(len(json.loads(template["embedding"])), 128)
                self.assertFalse(template["embedding"].startswith("data:image"))
                self.assertNotIn("data:image", template["embedding"])
                audit = query_one(
                    "SELECT id FROM audit_logs WHERE action = 'biometric.enroll' AND entity_id = ?",
                    (str(employee["id"]),),
                )
                self.assertIsNotNone(audit)

            page = admin.get(f"/employees/{employee['id']}/biometric")
            self.assertEqual(page.status_code, 200)
            self.assertIn("محرك التعرف جاهز", page.get_data(as_text=True))

        with self.app.app_context():
            employee = dict(query_one("SELECT * FROM employees WHERE id = ?", (employee["id"],)))
            ok, message, score = verify_face(employee, face_frames(FIXTURES / "face_a.jpg"))
            self.assertTrue(ok, message)
            self.assertGreaterEqual(score or 0, 0.363)
            denied, message, score = verify_face(employee, face_frames(FIXTURES / "face_b.jpg"))
            self.assertFalse(denied, message)
            self.assertLess(score or 1, 0.363)

        with self.app.test_client() as kiosk:
            response = self.kiosk_post(
                kiosk,
                {
                    "employee_no": "TEST-120", "pin": "1234", "event_type": "in", "method": "face",
                    "face_frames": json.dumps(face_frames(FIXTURES / "face_a.jpg")),
                    "frame_hash": "test-hash",
                },
            )
            self.assertEqual(response.status_code, 200)
            with self.app.app_context():
                event = query_one(
                    """SELECT * FROM attendance_events WHERE employee_id = ?
                       AND event_type = 'in' ORDER BY id DESC LIMIT 1""",
                    (employee["id"],),
                )
            self.assertIsNotNone(event)
            self.assertEqual(event["verification_method"], "face")
            self.assertEqual(event["verification_status"], "verified")
            self.assertGreater(event["verification_score"], 0.363)

            response = self.kiosk_post(
                kiosk,
                {
                    "employee_no": "TEST-120", "pin": "1234", "event_type": "out", "method": "face",
                    "face_frames": json.dumps(face_frames(FIXTURES / "face_b.jpg")),
                    "frame_hash": "test-hash-2",
                },
            )
            self.assertIn("لا يطابق", response.get_data(as_text=True))
            with self.app.app_context():
                out_count = query_one(
                    """SELECT COUNT(*) AS c FROM attendance_events WHERE employee_id = ?
                       AND event_type = 'out'""",
                    (employee["id"],),
                )["c"]
            self.assertEqual(out_count, 0)

    # ------------------------------------------------------------------
    # 5) التحقق بالوجه من حساب الموظف
    # ------------------------------------------------------------------
    def test_05_employee_self_face_checkin(self):
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            employee = self.create_employee(admin, "TEST-130", "موظف وجه ذاتي")
            self.create_user(admin, employee, "test_employee_130")
            self.enroll_face(admin, employee)

        with self.app.test_client() as client:
            self.login(client, "test_employee_130", "Test@12345")
            token = self.token_for(client, "/attendance/me")
            response = client.post(
                "/attendance/check-in",
                data={
                    "method": "face",
                    "face_frames": json.dumps(face_frames(FIXTURES / "face_a.jpg")),
                    "frame_hash": "self-hash",
                    "_csrf": token,
                },
                follow_redirects=True,
            )
            self.assertEqual(response.status_code, 200)
            with self.app.app_context():
                event = query_one(
                    """SELECT * FROM attendance_events WHERE employee_id = ?
                       AND event_type = 'in' ORDER BY id DESC LIMIT 1""",
                    (employee["id"],),
                )
            self.assertIsNotNone(event)
            self.assertEqual(event["source"], "face")
            self.assertGreater(event["verification_score"], 0.363)

    # ------------------------------------------------------------------
    # 6) الإجازات + نطاق المدير
    # ------------------------------------------------------------------
    def test_06_leave_flow_balance_and_scope(self):
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            employee = self.create_employee(admin, "TEST-140", "موظف إجازة", branch_id=1, department_id=1)
            self.create_user(admin, employee, "test_employee_140")
            outside = self.create_employee(admin, "TEST-141", "موظف خارج النطاق", branch_id=2, department_id=5)

        with self.app.app_context():
            leave_type = dict(query_one("SELECT * FROM leave_types WHERE name = 'إجازة سنوية'"))

        with self.app.test_client() as client:
            self.login(client, "test_employee_140", "Test@12345")
            token = self.token_for(client, "/leaves/new")
            response = client.post(
                "/leaves/new",
                data={
                    "leave_type_id": str(leave_type["id"]),
                    "start_date": "2027-01-04",
                    "end_date": "2027-01-05",
                    "reason": "سفر عائلي",
                    "_csrf": token,
                },
                follow_redirects=True,
            )
            self.assertIn("تم إرسال طلب الإجازة", response.get_data(as_text=True))

        with self.app.app_context():
            leave = query_one(
                "SELECT * FROM leave_requests WHERE employee_id = ? ORDER BY id DESC LIMIT 1",
                (employee["id"],),
            )
            self.assertEqual(leave["status"], "pending")

        with self.app.test_client() as manager:
            self.login(manager, "manager", "Manager@123")
            token = self.token_for(manager, "/leaves")
            manager.post(
                f"/leaves/{leave['id']}/decide",
                data={"action": "approve", "_csrf": token},
                follow_redirects=True,
            )

        with self.app.app_context():
            leave = query_one("SELECT * FROM leave_requests WHERE id = ?", (leave["id"],))
            self.assertEqual(leave["status"], "approved")
            balance = query_one(
                """SELECT * FROM leave_balances
                   WHERE employee_id = ? AND leave_type_id = ? AND year = 2027""",
                (employee["id"], leave_type["id"]),
            )
            self.assertIsNotNone(balance)
            self.assertGreaterEqual(balance["used_days"], 2)

        # طلب خارج نطاق المدير لا يُعتمد
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            token = self.token_for(admin, "/leaves/new")
            admin.post(
                "/leaves/new",
                data={
                    "employee_id": str(outside["id"]),
                    "leave_type_id": str(leave_type["id"]),
                    "start_date": "2027-02-01",
                    "end_date": "2027-02-02",
                    "reason": "اختبار النطاق",
                    "_csrf": token,
                },
                follow_redirects=True,
            )
        with self.app.app_context():
            outside_leave = query_one(
                "SELECT * FROM leave_requests WHERE employee_id = ? ORDER BY id DESC LIMIT 1",
                (outside["id"],),
            )
        with self.app.test_client() as manager:
            self.login(manager, "manager", "Manager@123")
            token = self.token_for(manager, "/leaves")
            manager.post(
                f"/leaves/{outside_leave['id']}/decide",
                data={"action": "approve", "_csrf": token},
                follow_redirects=True,
            )
            self.assertNotIn(outside["full_name"], manager.get("/employees").get_data(as_text=True))
        with self.app.app_context():
            outside_leave = query_one(
                "SELECT status FROM leave_requests WHERE id = ?", (outside_leave["id"],)
            )
            self.assertEqual(outside_leave["status"], "pending")

    # ------------------------------------------------------------------
    # 7) تصحيح السجل
    # ------------------------------------------------------------------
    def test_07_correction_flow(self):
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            employee = self.create_employee(admin, "TEST-150", "موظف تصحيح")
            self.create_user(admin, employee, "test_employee_150")

        with self.app.test_client() as client:
            self.login(client, "test_employee_150", "Test@12345")
            token = self.token_for(client, "/corrections/new")
            client.post(
                "/corrections/new",
                data={
                    "work_date": "2026-12-01",
                    "request_type": "missing_in",
                    "proposed_in": "08:05",
                    "reason": "نسيت تسجيل الحضور",
                    "_csrf": token,
                },
                follow_redirects=True,
            )
        with self.app.app_context():
            correction = query_one(
                "SELECT * FROM correction_requests WHERE employee_id = ? ORDER BY id DESC LIMIT 1",
                (employee["id"],),
            )
            self.assertEqual(correction["status"], "pending")

        with self.app.test_client() as manager:
            self.login(manager, "manager", "Manager@123")
            token = self.token_for(manager, "/corrections")
            manager.post(
                f"/corrections/{correction['id']}/decide",
                data={"action": "approve", "note": "موافق", "_csrf": token},
                follow_redirects=True,
            )
        with self.app.app_context():
            correction = query_one("SELECT * FROM correction_requests WHERE id = ?", (correction["id"],))
            self.assertEqual(correction["status"], "approved")
            override = query_one(
                "SELECT * FROM attendance_overrides WHERE employee_id = ? AND work_date = '2026-12-01'",
                (employee["id"],),
            )
            self.assertIsNotNone(override)
            self.assertIsNotNone(override["override_in"])
            self.assertIsNotNone(query_one(
                "SELECT id FROM audit_logs WHERE action = 'correction.approve' AND entity_id = ?",
                (str(correction["id"]),),
            ))

    # ------------------------------------------------------------------
    # 8) العمل الإضافي
    # ------------------------------------------------------------------
    def test_08_overtime_flow(self):
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            employee = self.create_employee(admin, "TEST-160", "موظف إضافي")
            self.create_user(admin, employee, "test_employee_160")

        with self.app.test_client() as client:
            self.login(client, "test_employee_160", "Test@12345")
            token = self.token_for(client, "/overtime")
            client.post(
                "/overtime/new",
                data={
                    "work_date": "2026-12-08", "start_time": "18:00", "end_time": "20:00",
                    "reason": "إتمام مشروع", "_csrf": token,
                },
                follow_redirects=True,
            )
        with self.app.app_context():
            overtime = query_one(
                "SELECT * FROM overtime_requests WHERE employee_id = ? ORDER BY id DESC LIMIT 1",
                (employee["id"],),
            )
            self.assertEqual(overtime["status"], "pending")
            self.assertAlmostEqual(overtime["hours"], 2.0, places=2)

        with self.app.test_client() as manager:
            self.login(manager, "manager", "Manager@123")
            token = self.token_for(manager, "/overtime")
            manager.post(
                f"/overtime/{overtime['id']}/decide",
                data={"action": "approve", "_csrf": token},
                follow_redirects=True,
            )
        with self.app.app_context():
            overtime = query_one("SELECT status FROM overtime_requests WHERE id = ?", (overtime["id"],))
            self.assertEqual(overtime["status"], "approved")

    # ------------------------------------------------------------------
    # 9) التقارير والتصدير
    # ------------------------------------------------------------------
    def test_09_reports_and_exports(self):
        with self.app.test_client() as client:
            self.login(client, "admin", "Admin@123")
            for report_type in ("daily", "monthly", "leaves", "overtime", "corrections", "payroll", "audit"):
                response = client.get(
                    f"/reports?type={report_type}&from=2026-12-01&to=2026-12-10"
                )
                self.assertEqual(response.status_code, 200, report_type)

            response = client.get("/reports/export.csv?type=monthly&from=2026-12-01&to=2026-12-10")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "text/csv")
            self.assertEqual(response.data[:3], b"\xef\xbb\xbf")

            token = self.token_for(client, "/reports?type=payroll")
            response = client.post(
                "/reports/payroll/export",
                data={"from": "2026-12-01", "to": "2026-12-10", "_csrf": token},
                follow_redirects=True,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "text/csv")

    # ------------------------------------------------------------------
    # 10) الصلاحيات
    # ------------------------------------------------------------------
    def test_10_role_permissions(self):
        with self.app.test_client() as client:
            self.login(client, "manager", "Manager@123")
            self.assertEqual(client.get("/admin/users").status_code, 403)
            self.assertEqual(client.get("/admin/audit").status_code, 403)

        with self.app.test_client() as client:
            self.login(client, "employee", "Employee@123")
            self.assertEqual(client.get("/admin/users").status_code, 403)
            self.assertEqual(client.get("/admin/audit").status_code, 403)
            self.assertIn(client.get("/employees").status_code, (302, 303))

        with self.app.test_client() as client:
            self.login(client, "auditor", "Audit@123")
            self.assertEqual(client.get("/admin/audit").status_code, 200)
            token = self.token_for(client, "/leaves")
            response = client.post(
                "/leaves/1/decide", data={"action": "approve", "_csrf": token}
            )
            self.assertEqual(response.status_code, 403)

    # ------------------------------------------------------------------
    # 11) الوردية الليلية
    # ------------------------------------------------------------------
    def test_11_overnight_shift(self):
        with self.app.app_context():
            night = query_one("SELECT * FROM work_schedules WHERE name = 'الوردية الليلية'")
            branch = query_one("SELECT * FROM branches ORDER BY id LIMIT 1")
            employee_id = insert(
                """INSERT INTO employees
                   (company_id, branch_id, employee_no, full_name, status, employment_type, face_consent)
                   VALUES (1, ?, 'TEST-NIGHT-2', 'موظف وردية ليلية 2', 'active', 'full', 0)""",
                (branch["id"],),
            )
            execute(
                """INSERT INTO employee_shift_assignments
                   (company_id, employee_id, schedule_id, effective_from)
                   VALUES (1, ?, ?, '2026-01-01')""",
                (employee_id, night["id"]),
            )
            employee = dict(query_one("SELECT * FROM employees WHERE id = ?", (employee_id,)))
            late = datetime(2026, 12, 9, 22, 5)
            early = datetime(2026, 12, 10, 6, 10)
            self.assertEqual(resolve_work_date(employee_id, 1, late), date(2026, 12, 9))
            self.assertEqual(resolve_work_date(employee_id, 1, early), date(2026, 12, 9))
            ok_in, message_in, _ = record_punch(
                employee, "in", source="kiosk", method="pin", at=late, allow_repeat=True
            )
            ok_out, message_out, _ = record_punch(
                employee, "out", source="kiosk", method="pin", at=early, allow_repeat=True
            )
            self.assertTrue(ok_in, message_in)
            self.assertTrue(ok_out, message_out)
            summary = compute_summary(employee, date(2026, 12, 9), persist=False)
            self.assertIsNotNone(summary["first_in"])
            self.assertIsNotNone(summary["last_out"])
            self.assertGreater(summary["worked_minutes"], 6 * 60)

    # ------------------------------------------------------------------
    # 12) مسارات فشل الوجه
    # ------------------------------------------------------------------
    def test_12_face_failure_paths(self):
        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            employee = self.create_employee(admin, "TEST-170", "موظف بلا وجه")

        good_frames = face_frames(FIXTURES / "face_a.jpg")
        with self.app.app_context():
            employee = dict(query_one("SELECT * FROM employees WHERE id = ?", (employee["id"],)))
            ok, message, _ = verify_face(employee, good_frames)
            self.assertFalse(ok)
            self.assertIn("موافقة", message)

        with self.app.test_client() as admin:
            self.login(admin, "admin", "Admin@123")
            enrolled = self.create_employee(admin, "TEST-171", "موظف حيوية")
            self.enroll_face(admin, enrolled)
        with self.app.app_context():
            enrolled = dict(query_one("SELECT * FROM employees WHERE id = ?", (enrolled["id"],)))
            identical = face_frames(FIXTURES / "face_a.jpg", shifts=(0, 0, 0))
            ok, message, _ = verify_face(enrolled, identical)
            self.assertFalse(ok)
            self.assertIn("حركة", message)

            from attendance.db import set_setting

            set_setting(enrolled["company_id"], "face_enabled", "0")
            ok, message, _ = verify_face(enrolled, good_frames)
            self.assertFalse(ok)
            self.assertIn("غير مفعّل", message)
            set_setting(enrolled["company_id"], "face_enabled", "1")

    # ------------------------------------------------------------------
    # 13) CSRF
    # ------------------------------------------------------------------
    def test_13_csrf_enforced(self):
        with self.app.test_client() as client:
            self.login(client, "employee", "Employee@123")
            response = client.post("/attendance/check-out", data={})
            self.assertEqual(response.status_code, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
