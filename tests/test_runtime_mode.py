"""Tests for shared runtime mode (primary, readonly, drain), health/readiness probes, and write blocking."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from fastapi.testclient import TestClient

from app import app as homestead_app
from inventory.app import app as inventory_app
from shared.db import get_connection, migrate
from shared.runtime_mode import get_replica_lag_seconds, get_runtime_mode


class RuntimeModeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_dir = Path(self._tmp.name)
        self.db_path = self.db_dir / "homestead.db"
        self.mode_file = self.db_dir / ".runtime_mode"
        self.stamp_file = self.db_dir / ".replica_synced_at"
        self._orig_env = {
            k: os.environ.get(k)
            for k in ("FARM_DB_PATH", "APP_MODE", "APP_NODE_ID", "APP_MODE_FILE", "REPLICA_STAMP_FILE")
        }
        os.environ["FARM_DB_PATH"] = str(self.db_path)
        os.environ["APP_MODE"] = "primary"
        os.environ["APP_NODE_ID"] = "vps-test"
        os.environ.pop("APP_MODE_FILE", None)
        os.environ.pop("REPLICA_STAMP_FILE", None)
        migrate()

    def tearDown(self):
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_primary_healthz_and_readyz(self):
        for name, fastapi_app in (("homestead", homestead_app), ("inventory", inventory_app)):
            client = TestClient(fastapi_app)
            h = client.get("/healthz")
            self.assertEqual(h.status_code, 200, name)
            body = h.json()
            self.assertTrue(body["ok"])
            self.assertEqual(body["service"], name)
            self.assertEqual(body["node_id"], "vps-test")
            self.assertEqual(body["mode"], "primary")
            self.assertGreater(body["db_schema_version"], 0)
            self.assertEqual(len(body["db_fingerprint"]), 12)
            self.assertEqual(h.headers.get("x-runtime-mode"), "primary")
            self.assertEqual(h.headers.get("x-node-id"), "vps-test")

            r = client.get("/readyz")
            self.assertEqual(r.status_code, 200, name)
            self.assertTrue(r.json()["ready"])

    def test_hot_switch_mode_file_and_replica_lag(self):
        self.assertEqual(get_runtime_mode(), "primary")
        self.mode_file.write_text("readonly\n", encoding="utf-8")
        self.assertEqual(get_runtime_mode(), "readonly")
        self.mode_file.write_text("drain", encoding="utf-8")
        self.assertEqual(get_runtime_mode(), "drain")

        self.stamp_file.write_text(str(time.time() - 15), encoding="utf-8")
        lag = get_replica_lag_seconds()
        self.assertIsNotNone(lag)
        self.assertGreaterEqual(lag, 14)
        self.assertLess(lag, 30)

    def test_readonly_blocks_mutations_and_enforces_query_only(self):
        self.mode_file.write_text("readonly", encoding="utf-8")

        # SQLite connection must reject writes with PRAGMA query_only = ON
        conn = get_connection()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO settings (key, value) VALUES ('ro_test', '1')")
        finally:
            conn.close()

        # migrate() must be a safe no-op in readonly mode
        self.assertEqual(migrate(), [])

        # API and Stripe webhook mutations return 503 with Retry-After
        inv_client = TestClient(inventory_app)
        wh = inv_client.post("/webhooks/stripe", content=b"{}")
        self.assertEqual(wh.status_code, 503)
        self.assertEqual(wh.headers.get("retry-after"), "30")
        self.assertEqual(wh.json()["error"], "readonly_mode")

        api_resp = inv_client.post("/api/contact", json={"name": "Test"})
        self.assertEqual(api_resp.status_code, 503)
        self.assertEqual(api_resp.json()["error"], "readonly_mode")

        # HTML form POST redirects with mode_msg banner
        hs_client = TestClient(homestead_app)
        form_resp = hs_client.post("/login", data={"username": "a", "password": "b"}, follow_redirects=False)
        self.assertEqual(form_resp.status_code, 303)
        self.assertIn("mode_msg=", form_resp.headers.get("location", ""))

        # /login renders readonly banner and disables form inputs
        for fastapi_app in (homestead_app, inventory_app):
            login_html = TestClient(fastapi_app).get("/login").text
            self.assertIn("Read-Only Standby Mode", login_html)
            self.assertIn("Sign-in paused (Read-Only)", login_html)

        # /demo still initializes and redirects cleanly in readonly mode
        demo_resp = hs_client.get("/demo", follow_redirects=False)
        self.assertEqual(demo_resp.status_code, 303)

        # /healthz and /readyz both remain 200 in readonly mode
        self.assertEqual(hs_client.get("/healthz").status_code, 200)
        self.assertEqual(hs_client.get("/readyz").status_code, 200)

    def test_drain_mode_marks_readyz_503_and_healthz_200(self):
        self.mode_file.write_text("drain", encoding="utf-8")
        for name, fastapi_app in (("homestead", homestead_app), ("inventory", inventory_app)):
            client = TestClient(fastapi_app)
            h = client.get("/healthz")
            self.assertEqual(h.status_code, 200, name)
            self.assertEqual(h.json()["mode"], "drain")

            r = client.get("/readyz")
            self.assertEqual(r.status_code, 503, name)
            self.assertFalse(r.json()["ready"])
            self.assertEqual(r.json()["status"], "draining")

        inv_client = TestClient(inventory_app)
        wh = inv_client.post("/webhooks/stripe", content=b"{}")
        self.assertEqual(wh.status_code, 503)
        self.assertEqual(wh.json()["error"], "draining")


if __name__ == "__main__":
    unittest.main()
