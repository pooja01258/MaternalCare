"""Comprehensive unit and integration tests for MaternalCare prototype."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, timedelta

from abha_mock import lookup_abha_prototype, normalize_abha_number
from analytics import compute_analytics
from app import create_app
from database import (
    compact_database,
    get_connection,
    get_storage_stats,
    init_db,
    record_checkup,
    refresh_overdue_statuses,
)
from seed_data import seed_synthetic_data


class MaternalCareTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "test_maternal.db")
        os.environ["MATERNALCARE_DB"] = self.db_path
        seed_synthetic_data(db_path=self.db_path, patient_count=20, unregistered_abha_count=5)
        self.app = create_app(db_path=self.db_path, seed_if_empty=False)
        self.app.testing = True
        self.client = self.app.test_client()

    def tearDown(self) -> None:
        os.environ.pop("MATERNALCARE_DB", None)
        self.tmpdir.cleanup()

    def _login(self, username: str) -> None:
        resp = self.client.post(
            "/login",
            data={"username": username, "password": "demo123"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)

    def test_abha_normalization_and_mock_lookup(self) -> None:
        self.assertEqual(normalize_abha_number("27481930521847"), "27-4819-3052-1847")
        with self.assertRaises(ValueError):
            normalize_abha_number("12345")

        conn = get_connection(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT m.abha_number FROM mock_abha_registry m
                LEFT JOIN patients p ON p.abha_number = m.abha_number
                WHERE p.id IS NULL LIMIT 1
                """
            ).fetchone()
            self.assertIsNotNone(row)
            res = lookup_abha_prototype(conn, row["abha_number"])
            self.assertEqual(res["status"], "mock_abha_found")
            self.assertIn("Prototype simulation", res["prototype_notice"])
        finally:
            conn.close()

    def test_next_checkup_date_saved_and_displayed_not_scheduled_bug_fixed(self) -> None:
        self._login("staff_charminar")
        due_future = (date.today() + timedelta(days=21)).isoformat()
        resp = self.client.post(
            "/register",
            data={
                "full_name": "Test Patient Alpha",
                "age": "25",
                "phone": "9800999001",
                "address": "Demo Ward 1",
                "hospital_id": "1",
                "assigned_worker_id": "3",
                "initial_checkup_date": date.today().isoformat(),
                "initial_next_due": due_future,
            },
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn(due_future, html)
        self.assertIn("Next Due:", html)

        # Add a newer checkup with a different due date and verify it updates everywhere
        next_due_2 = (date.today() + timedelta(days=35)).isoformat()
        conn = get_connection(self.db_path)
        pid = conn.execute(
            "SELECT id FROM patients WHERE full_name = 'Test Patient Alpha'"
        ).fetchone()["id"]
        conn.close()

        resp2 = self.client.post(
            f"/patient/{pid}/checkup",
            data={
                "checkup_date": date.today().isoformat(),
                "bp_systolic": "118",
                "bp_diastolic": "76",
                "weight_kg": "58.2",
                "hb_level": "11.5",
                "notes": "Follow-up ANC check",
                "next_checkup_date": next_due_2,
            },
            follow_redirects=True,
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertIn(next_due_2, resp2.get_data(as_text=True))

        list_resp = self.client.get("/patients?q=Test+Patient+Alpha")
        self.assertIn(next_due_2, list_resp.get_data(as_text=True))

    def test_overdue_14_day_escalation_and_verified_resolution(self) -> None:
        conn = get_connection(self.db_path)
        try:
            cur = conn.execute(
                """
                INSERT INTO patients (
                    registration_id, full_name, age, phone, address,
                    hospital_id, assigned_worker_id, case_status, created_at
                )
                VALUES ('MC-TEST-9001', 'Escalation Test Woman', 26, '9800111222', 'Ward 9', 1, 3, 'active', '2026-10-01')
                """
            )
            pid = int(cur.lastrowid)
            conn.commit()

            # Checkup on Day 0 with due date Day 10
            record_checkup(
                conn, pid, "2026-10-01", 120, 80, 55.0, 11.2, "Initial", "2026-10-10", 1,
                as_of_date="2026-10-01",
            )
            # Marked overdue on Day 12 -> overdue_since = 2026-10-12 (NOT 10-10)
            refresh_overdue_statuses(conn, as_of_date="2026-10-12")
            p = conn.execute("SELECT case_status, overdue_since FROM patients WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(p["case_status"], "overdue")
            self.assertEqual(p["overdue_since"], "2026-10-12")

            # Day 25 (13 days from overdue_since, even though 15 days from due date) -> still overdue!
            refresh_overdue_statuses(conn, as_of_date="2026-10-25")
            p = conn.execute("SELECT case_status FROM patients WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(p["case_status"], "overdue")

            # Day 26 (14 days from overdue_since) -> escalates to authority!
            refresh_overdue_statuses(conn, as_of_date="2026-10-26")
            p = conn.execute("SELECT case_status FROM patients WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(p["case_status"], "escalated")
            esc_alert = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE patient_id = ? AND alert_type = 'escalation_14d'",
                (pid,),
            ).fetchone()[0]
            self.assertEqual(esc_alert, 1)

            # Verified checkup resolves case & clears overdue_since
            record_checkup(
                conn, pid, "2026-10-27", 116, 74, 56.0, 11.4, "Resolved visit", "2026-11-24", 1,
                verified=1, as_of_date="2026-10-27",
            )
            p = conn.execute("SELECT case_status, overdue_since FROM patients WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(p["case_status"], "active")
            self.assertIsNone(p["overdue_since"])
        finally:
            conn.close()

    def test_worker_pwa_and_role_permissions(self) -> None:
        # ASHA worker cannot open Authority dashboard (403)
        self._login("asha_anita")
        auth_resp = self.client.get("/authority")
        self.assertEqual(auth_resp.status_code, 403)

        # ASHA worker can open Worker PWA & manifest
        worker_resp = self.client.get("/worker")
        self.assertEqual(worker_resp.status_code, 200)
        self.assertIn("MaternalCare Worker", worker_resp.get_data(as_text=True))

        manifest = self.client.get("/manifest.webmanifest")
        self.assertEqual(manifest.status_code, 200)

        # Log a follow-up from Worker app on an assigned case
        conn = get_connection(self.db_path)
        assigned = conn.execute(
            "SELECT id FROM patients WHERE assigned_worker_id = (SELECT id FROM users WHERE username='asha_anita') LIMIT 1"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(assigned)

        fu_resp = self.client.post(
            f"/patient/{assigned['id']}/followup",
            data={
                "source": "worker",
                "followup_date": date.today().isoformat(),
                "outcome": "visited",
                "remarks": "Home visit confirmed clinic tomorrow",
            },
            follow_redirects=True,
        )
        self.assertEqual(fu_resp.status_code, 200)
        self.assertIn("Follow-up attempt recorded", fu_resp.get_data(as_text=True))

    def test_synthetic_analytics_and_compact_sqlite(self) -> None:
        conn = get_connection(self.db_path)
        try:
            data = compute_analytics(conn, self.db_path)
            self.assertEqual(data["summary"]["total_patients"], 20)
            self.assertGreater(data["summary"]["total_checkups"], 30)
            self.assertGreater(len(data["hospital_breakdown"]), 0)
            self.assertGreater(len(data["insights"]), 0)

            stats = get_storage_stats(conn, self.db_path)
            self.assertEqual(stats["auto_vacuum"], "INCREMENTAL")
            self.assertLess(stats["file_bytes"], 512 * 1024)
        finally:
            conn.close()

        compact_res = compact_database(self.db_path)
        self.assertEqual(compact_res["after"]["freelist_count"], 0)

        self._login("authority_dmo")
        resp = self.client.get("/api/analytics")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["summary"]["total_patients"], 20)

    def test_rate_limiter_enforces_429(self) -> None:
        self._login("staff_charminar")
        limiter = self.app.config["RATE_LIMITER"]
        limiter.reset()
        limiter.configure_tier("abha", max_requests=3, window_seconds=60)

        for _ in range(3):
            ok = self.client.get("/api/abha/lookup?abha=27113712511389")
            self.assertIn(ok.status_code, (200, 400))
            self.assertIn("X-RateLimit-Limit", ok.headers)

        blocked = self.client.get("/api/abha/lookup?abha=27113712511389")
        self.assertEqual(blocked.status_code, 429)
        self.assertIn("Retry-After", blocked.headers)
        self.assertEqual(blocked.get_json()["error"], "rate_limit_exceeded")

    def test_all_ui_routes_render_cleanly(self) -> None:
        self.assertEqual(self.client.get("/api/health").status_code, 200)
        self.assertEqual(self.client.get("/login").status_code, 200)

        self._login("staff_charminar")
        for path in ("/", "/patients", "/register", "/upcoming", "/history", "/dashboard", "/abha", "/analytics", "/system", "/worker"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"Failed on staff route {path}")

        self._login("authority_dmo")
        for path in ("/authority", "/upcoming", "/history", "/analytics", "/system", "/dashboard"):
            resp = self.client.get(path)
            self.assertEqual(resp.status_code, 200, f"Failed on authority route {path}")
        auth_html = self.client.get("/authority").get_data(as_text=True)
        self.assertIn("Staff Nurse Data", auth_html)
        self.assertIn("ASHA Worker Data", auth_html)
        self.assertIn("Authority Notifications", auth_html)

        # Ensure synthetic names are unique (no duplicate patient names)
        conn = get_connection(self.db_path)
        dup_names = conn.execute(
            "SELECT full_name FROM patients GROUP BY full_name HAVING COUNT(*) > 1"
        ).fetchall()
        conn.close()
        self.assertEqual(dup_names, [])

    def test_worker_location_tracking_and_address_phone(self) -> None:
        self._login("asha_anita")
        worker_html = self.client.get("/worker?tab=locations").get_data(as_text=True)
        self.assertIn("Address:", worker_html)
        self.assertIn("tel:", worker_html)

        conn = get_connection(self.db_path)
        assigned = conn.execute(
            "SELECT id FROM patients WHERE assigned_worker_id = (SELECT id FROM users WHERE username='asha_anita') LIMIT 1"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(assigned)

        loc_resp = self.client.post(
            "/api/worker/location",
            json={"latitude": 17.40123, "longitude": 78.47654, "patient_id": assigned["id"]},
        )
        self.assertEqual(loc_resp.status_code, 200)
        self.assertEqual(loc_resp.get_json()["latitude"], 17.40123)

        conn = get_connection(self.db_path)
        u_row = conn.execute(
            "SELECT last_lat, last_lng FROM users WHERE username = 'asha_anita'"
        ).fetchone()
        p_row = conn.execute(
            "SELECT latitude, longitude FROM patients WHERE id = ?",
            (assigned["id"],),
        ).fetchone()
        conn.close()
        self.assertAlmostEqual(u_row["last_lat"], 17.40123, places=5)
        self.assertAlmostEqual(p_row["longitude"], 78.47654, places=5)

    def test_hindsight_memory_retain_recall_reflect_and_learning_curve(self) -> None:
        self._login("staff_charminar")

        # /agent console renders cleanly
        agent_resp = self.client.get("/agent")
        self.assertEqual(agent_resp.status_code, 200)
        agent_html = agent_resp.get_data(as_text=True)
        self.assertIn("Hindsight AI Memory Agent", agent_html)
        self.assertIn("Learning Curve", agent_html)

        # Retain -> Recall -> Reflect via API for a patient bank
        bank_id = "patient:MC-2026-9999"
        r1 = self.client.post(
            "/api/agent/retain",
            json={
                "bank_id": bank_id,
                "content": "Mother prefers morning 9 AM visits; phone was unreachable so ASHA home visit succeeded.",
                "memory_type": "observation",
            },
        )
        self.assertEqual(r1.status_code, 201)
        data1 = r1.get_json()
        self.assertEqual(data1["interaction_count"], 1)
        self.assertIn("morning_preference", data1["entities"])
        self.assertIn("home_visit_effective", data1["entities"])

        r2 = self.client.post(
            "/api/agent/retain",
            json={
                "bank_id": bank_id,
                "content": "Checkup showed BP 148/96 and Hb 9.1 g/dL (anemia risk).",
                "memory_type": "experience",
            },
        )
        self.assertEqual(r2.status_code, 201)
        self.assertEqual(r2.get_json()["interaction_count"], 2)

        rec = self.client.get(f"/api/agent/recall?bank_id={bank_id}&q=morning+BP+home+visit")
        self.assertEqual(rec.status_code, 200)
        self.assertGreaterEqual(len(rec.get_json()["results"]), 2)

        ref = self.client.post(
            "/api/agent/reflect",
            json={"bank_id": bank_id, "query": "How should ASHA follow up with this mother?"},
        )
        self.assertEqual(ref.status_code, 200)
        ref_json = ref.get_json()
        self.assertIn("Pattern Forming", ref_json["maturity"]["stage"])
        self.assertIn("BP", ref_json["answer"])

        # Worker view also renders Hindsight Memory Brief
        self._login("asha_anita")
        w_html = self.client.get("/worker").get_data(as_text=True)
        self.assertIn("Hindsight Memory Brief", w_html)


if __name__ == "__main__":
    unittest.main()
