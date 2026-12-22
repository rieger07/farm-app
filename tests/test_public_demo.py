import io
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient

from app import app as homestead_app
from homestead.database import init_db, save_batch
from homestead.db.eggs import list_egg_logs
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.stock import list_stock
from shared.demo import clear_demo_cache
from shared.demo_seed import DEMO_PICKING_SLUG, DEMO_RESERVE_SLUG, DEMO_SHOP_SLUG, DEMO_USERNAME
from shared.ntfy import send_ntfy_message

REPO_ROOT = Path(__file__).resolve().parent.parent


class PublicDemoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_env = {
            k: os.environ.get(k)
            for k in (
                "FARM_DB_PATH",
                "DEMO_DB_PATH",
                "FARM_COOKIE_SECURE",
                "INVENTORY_COOKIE_SECURE",
                "DEMO_ENABLED",
                "DEMO_RESET_HOURS",
                "DEMO_RESET_COOLDOWN_SECONDS",
            )
        }
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "prod.db")
        os.environ["DEMO_DB_PATH"] = os.path.join(self.tmp.name, "prod_demo.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        os.environ["DEMO_ENABLED"] = "1"
        os.environ["DEMO_RESET_HOURS"] = "4"
        os.environ["DEMO_RESET_COOLDOWN_SECONDS"] = "60"
        clear_demo_cache()
        init_db()
        init_inventory_db()
        self.hs = TestClient(homestead_app)
        self.il = TestClient(inventory_app)

    def tearDown(self):
        clear_demo_cache()
        for k, prev in self.prev_env.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev
        self.tmp.cleanup()

    def _register_real_owner(self) -> tuple[int, str]:
        r = self.hs.post(
            "/register",
            data={
                "display_name": "Real Owner",
                "username": "realowner",
                "password": "secret-password",
            },
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(
            self.hs.post(
                "/batches/save",
                data={
                    "name": "Real Production Flock",
                    "species": "chicken chicks",
                    "start_date": "2026-04-01",
                    "initial_quantity": "50",
                    "lifecycle_type": "direct_arrival",
                },
                follow_redirects=False,
            ).status_code,
            303,
        )
        # Log in on Iron Ledger as the same real user (ensure_user_merchant_workspace already created merchant 1)
        r_il = self.il.post(
            "/login",
            data={"username": "realowner", "password": "secret-password"},
            follow_redirects=False,
        )
        self.assertEqual(r_il.status_code, 303)

        # Create a live public shop in production DB with a non-demo slug
        r_shop = self.il.post(
            "/farm-stand/settings",
            data={
                "shop_enabled": "1",
                "shop_slug": "real-prod-stand",
                "shop_porch_enabled": "1",
                "shop_market_hold_enabled": "1",
                "shop_pickup_instructions": "Real Production Porch Cooler",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_shop.status_code, 303)

        # Create a live public picking batch with non-demo slug in production DB
        b_id = save_batch(
            {
                "name": "Live Real Public Batch",
                "species": "chicken chicks",
                "start_date": "2026-05-01",
                "quantity": 10,
                "lifecycle_type": "direct_arrival",
            },
            user_id=1,
        )
        r_pk = self.hs.post(
            f"/api/batches/{b_id}/picking",
            json={"picking_enabled": True},
        )
        self.assertEqual(r_pk.status_code, 200)
        real_slug = r_pk.json()["picking_slug"]
        self.assertTrue(real_slug)
        self.assertFalse(real_slug.startswith("demo-"))
        return b_id, real_slug

    def test_marketing_and_auth_entry_links(self):
        for rel in ("site/products.html", "site/index.html"):
            txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("https://ledger.ironcladsystems.dev/demo", txt, rel)
            self.assertIn("https://farm.ironcladsystems.dev/demo", txt, rel)

        self.assertIn('href="/demo"', self.hs.get("/home").text)
        self.assertIn('href="/demo"', self.hs.get("/login").text)
        self.assertIn('href="/demo"', self.il.get("/login").text)
        self.assertIn('href="/demo"', self.il.get("/signup").text)

    def test_physical_db_isolation_and_full_page_coverage(self):
        # Create real owner first so production DB has real data that must never mix with demo
        _, live_slug = self._register_real_owner()

        # Enter Homestead demo
        r_hs = self.hs.get("/demo", follow_redirects=False)
        self.assertEqual(r_hs.status_code, 303)
        self.assertEqual(r_hs.headers["location"], "/")
        self.assertEqual(r_hs.headers.get("x-robots-tag"), "noindex, nofollow")

        # Enter Iron Ledger demo
        r_il = self.il.get("/demo", follow_redirects=False)
        self.assertEqual(r_il.status_code, 303)
        self.assertEqual(r_il.headers.get("x-robots-tag"), "noindex, nofollow")

        # Verify demo DB exists and production DB has ZERO demo users or demo batches
        self.assertTrue(os.path.exists(os.environ["DEMO_DB_PATH"]))
        with get_connection() as prod_conn:
            demo_user_in_prod = prod_conn.execute(
                "SELECT 1 FROM users WHERE username = ?", (DEMO_USERNAME,)
            ).fetchone()
            self.assertIsNone(demo_user_in_prod)
            prod_batches = [
                r["name"] for r in prod_conn.execute("SELECT name FROM batches").fetchall()
            ]
            self.assertNotIn("Spring Cornish Cross #1", prod_batches)

        # Every core Homestead page renders 200 with Live Demo banner and zero template errors
        hs_pages = (
            "/",
            "/batches",
            "/eggs",
            "/herds",
            "/customers",
            "/feed",
            "/financials?tab=taxes",
            "/financials?tab=insights&sub=feed",
            "/financials?tab=insights&sub=batches",
            "/financials?tab=insights&sub=herds",
            "/financials?tab=insights&sub=cashflow",
            "/notes",
            "/settings",
            f"/pick/{DEMO_PICKING_SLUG}",
            f"/reserve/{DEMO_RESERVE_SLUG}",
        )
        for path in hs_pages:
            resp = self.hs.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(resp.headers.get("x-demo-mode"), "1", path)
            self.assertEqual(resp.headers.get("x-robots-tag"), "noindex, nofollow", path)
            self.assertEqual(resp.headers.get("cache-control"), "no-store", path)
            self.assertNotIn("|safe", resp.text, path)
            if not path.startswith(("/pick/", "/reserve/")):
                self.assertIn("Meadowbrook Heritage Farm", resp.text, path)
                self.assertIn("Live Demo", resp.text, path)
            if path not in (
                "/financials?tab=insights&sub=herds",
                "/financials?tab=insights&sub=cashflow",
            ):
                self.assertNotIn("Real Production Flock", resp.text, path)

        # Also open dynamic batch detail, harvest, preorders & pickup routes for active Cornish batch
        r_batches = self.hs.get("/batches")
        self.assertIn("Spring Cornish Cross #1", r_batches.text)

        # Verify Finding #1 (Duck species enabled) and Finding #2 (Egg SKUs linked) in Demo Mode
        r_radar = self.hs.get("/")
        self.assertEqual(r_radar.status_code, 200)
        self.assertIn('id="radar-species-pills"', r_radar.text)
        self.assertIn("Duck", r_radar.text)

        r_eggs = self.hs.get("/eggs")
        self.assertEqual(r_eggs.status_code, 200)
        self.assertIn('class="sticky-species-bar"', r_eggs.text)
        self.assertIn("Duck", r_eggs.text)
        self.assertIn("Pasture-Raised Chicken Eggs", r_eggs.text)
        self.assertNotIn("Link Chicken Egg SKU", r_eggs.text)

        r_eggs_duck = self.hs.get("/eggs?species=duck")
        self.assertEqual(r_eggs_duck.status_code, 200)
        self.assertIn("Pasture-Raised Duck Eggs", r_eggs_duck.text)
        self.assertNotIn("Link Duck Egg SKU", r_eggs_duck.text)
        # Query demo DB directly for Spring Cornish Cross #1 ID & Herd IDs
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        dconn.row_factory = sqlite3.Row
        try:
            cornish_id = dconn.execute(
                "SELECT id FROM batches WHERE name = 'Spring Cornish Cross #1'"
            ).fetchone()["id"]
            kune_batch_id = dconn.execute(
                "SELECT id FROM batches WHERE name = 'Kune Breeders Litter — Last Fall'"
            ).fetchone()["id"]
        finally:
            dconn.close()

        for sub_path in (
            f"/batches/{cornish_id}",
            f"/batches/{cornish_id}/harvest",
            f"/batches/{cornish_id}/preorders",
            f"/batches/{cornish_id}/pickup",
            f"/batches/{kune_batch_id}/pickup",
        ):
            r_sub = self.hs.get(sub_path)
            self.assertEqual(r_sub.status_code, 200, sub_path)
            self.assertEqual(r_sub.headers.get("x-demo-mode"), "1", sub_path)

        # Every core Iron Ledger page renders 200 in Demo Mode with seeded & bridged sales
        for path in ("/inventory", "/sales", "/insights", "/costs", "/costs?tab=supplies", "/market-day", "/farm-stand", "/quick-sale", "/settings"):
            resp = self.il.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(resp.headers.get("x-demo-mode"), "1", path)
            self.assertEqual(resp.headers.get("x-robots-tag"), "noindex, nofollow", path)
            self.assertEqual(resp.headers.get("cache-control"), "no-store", path)
            self.assertIn("Meadowbrook Heritage Farm", resp.text, path)
            self.assertIn("Live Demo", resp.text, path)

        farm_stand_html = self.il.get("/farm-stand").text
        self.assertIn("FS-DEMO1", farm_stand_html)
        self.assertIn("Elena Alvarez", farm_stand_html)

        # Public Farm Stand storefront renders 200 in Demo Mode with listed products
        r_demo_shop = self.il.get(f"/shop/{DEMO_SHOP_SLUG}")
        self.assertEqual(r_demo_shop.status_code, 200)
        self.assertEqual(r_demo_shop.headers.get("x-demo-mode"), "1")
        self.assertIn("Pasture-Raised Chicken Eggs", r_demo_shop.text)
        self.assertIn("Raw Wildflower Honey", r_demo_shop.text)

        # Homestead Schedule F tax packet zip downloads cleanly in Demo Mode
        r_zip = self.hs.get("/financials/schedule-f-packet.zip?year=all")
        self.assertEqual(r_zip.status_code, 200)
        self.assertEqual(r_zip.headers.get("x-demo-mode"), "1")
        self.assertIn("application/zip", r_zip.headers.get("content-type", ""))
        with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
            names = set(zf.namelist())
            self.assertEqual(len(names), 6)
            for prefix in (
                "schedule_f_summary_",
                "income_ledger_",
                "expense_ledger_",
                "receipt_index_",
                "monthly_pnl_",
            ):
                self.assertTrue(any(n.startswith(prefix) for n in names), f"Missing {prefix} in {names}")
            self.assertIn("README_FOR_CPA.txt", names)
            self.assertIsNone(zf.testzip())

        ins_html = self.il.get("/insights?period=all").text
        self.assertIn("Product profit &amp; margins", ins_html)
        self.assertIn("Gross profit", ins_html)
        self.assertIn("16 oz Glass Honey Jar", self.il.get("/costs?tab=supplies").text)

        sales_html = self.il.get("/sales?period=all").text
        self.assertIn("Spring Cornish Cross #1", sales_html)
        self.assertIn("Homestead", sales_html)

        # Service worker bumped and blocks caching demo quick-sale responses
        sw_txt = self.il.get("/sw.js").text
        self.assertIn("const CACHE = 'il-v", sw_txt)
        self.assertIn("x-demo-mode", sw_txt)

        # Non-demo /pick/<slug> ALWAYS bypasses demo mode and loads real production batch even with demo cookie!
        r_live_pick = self.hs.get(f"/pick/{live_slug}")
        self.assertEqual(r_live_pick.status_code, 200)
        self.assertIsNone(r_live_pick.headers.get("x-demo-mode"))
        self.assertIn("Live Real Public Batch", r_live_pick.text)

        # Non-demo /shop/<slug> ALWAYS bypasses demo mode and loads real production shop even with demo cookie!
        r_live_shop = self.il.get("/shop/real-prod-stand")
        self.assertEqual(r_live_shop.status_code, 200)
        self.assertIsNone(r_live_shop.headers.get("x-demo-mode"))
        self.assertIn("Real Production Porch Cooler", r_live_shop.text)
        self.assertNotIn("Meadowbrook Heritage Farm", r_live_shop.text)

    def test_interactive_demo_writes_cross_app_sync_reset_and_auto_expire(self):
        self._register_real_owner()
        self.assertEqual(self.hs.get("/demo", follow_redirects=False).status_code, 303)
        self.assertEqual(self.il.get("/demo", follow_redirects=False).status_code, 303)

        # Log an egg collection in Homestead Demo -> lands in demo DB only, not production DB
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        dconn.row_factory = sqlite3.Row
        try:
            honey_sku = dconn.execute(
                "SELECT id FROM skus WHERE name = 'Raw Wildflower Honey'"
            ).fetchone()["id"]
            honey_before = dconn.execute(
                "SELECT COALESCE(SUM(delta), 0) AS qty FROM stock_ledger WHERE sku_id = ?",
                (honey_sku,),
            ).fetchone()["qty"]
            demo_egg_count_before = dconn.execute("SELECT COUNT(*) FROM egg_logs").fetchone()[0]
        finally:
            dconn.close()
        self.assertEqual(honey_before, 3)

        # Quick Sale in Iron Ledger Demo decrements Honey stock from 3 -> 2 in demo DB only
        r_sale = self.il.post(
            "/api/cash-sale",
            json={
                "client_uuid": "demo-qs-honey-1",
                "items": [{"sku_id": honey_sku, "quantity": 1}],
                "payment_type": "cash",
                "cash_received_cents": 1400,
            },
        )
        self.assertEqual(r_sale.status_code, 200)
        self.assertEqual(r_sale.headers.get("x-demo-mode"), "1")

        # Log 15 eggs in Homestead Demo
        r_egg = self.hs.post(
            "/eggs/log",
            data={"log_date": "2026-12-01", "species": "chicken", "total_collected": "15"},
            follow_redirects=False,
        )
        self.assertEqual(r_egg.status_code, 303)

        # Verify production DB has 0 egg_logs and 0 stock_ledger entries!
        self.assertEqual(list_egg_logs(1), [])
        self.assertEqual(list_stock(1), [])

        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        try:
            honey_after = dconn.execute(
                "SELECT COALESCE(SUM(delta), 0) FROM stock_ledger WHERE sku_id = ?",
                (honey_sku,),
            ).fetchone()[0]
            demo_egg_count_after = dconn.execute("SELECT COUNT(*) FROM egg_logs").fetchone()[0]
        finally:
            dconn.close()
        self.assertEqual(honey_after, 2)
        self.assertEqual(demo_egg_count_after, demo_egg_count_before + 1)

        # Manual Reset restores clean baseline (Honey=3, egg count=before)
        r_reset1 = self.il.post(
            "/demo/reset",
            data={"next_url": "/inventory"},
            follow_redirects=False,
        )
        self.assertEqual(r_reset1.status_code, 303)
        self.assertIn("restored", r_reset1.headers["location"].lower())

        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        try:
            honey_reset = dconn.execute(
                "SELECT COALESCE(SUM(delta), 0) FROM stock_ledger WHERE sku_id = ?",
                (honey_sku,),
            ).fetchone()[0]
            demo_egg_reset = dconn.execute("SELECT COUNT(*) FROM egg_logs").fetchone()[0]
        finally:
            dconn.close()
        self.assertEqual(honey_reset, 3)
        self.assertEqual(demo_egg_reset, demo_egg_count_before)

        # Second immediate Reset triggers cooldown notice
        r_reset2 = self.il.post(
            "/demo/reset",
            data={"next_url": "/inventory"},
            follow_redirects=False,
        )
        self.assertEqual(r_reset2.status_code, 303)
        self.assertIn("wait", r_reset2.headers["location"].lower())

        # Stale demo_seeded_at auto-rebuilds transparently without logging visitor out
        self.il.post(
            "/api/cash-sale",
            json={
                "client_uuid": "demo-qs-honey-stale",
                "items": [{"sku_id": honey_sku, "quantity": 1}],
                "payment_type": "cash",
                "cash_received_cents": 1400,
            },
        )
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        try:
            dconn.execute(
                "UPDATE settings SET value = '2020-01-01T00:00:00' WHERE key = 'demo_seeded_at'"
            )
            dconn.commit()
        finally:
            dconn.close()
        clear_demo_cache()

        r_inv = self.il.get("/inventory")
        self.assertEqual(r_inv.status_code, 200)
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        try:
            honey_reseeded = dconn.execute(
                "SELECT COALESCE(SUM(delta), 0) FROM stock_ledger WHERE sku_id = ?",
                (honey_sku,),
            ).fetchone()[0]
        finally:
            dconn.close()
        self.assertEqual(honey_reseeded, 3)

        # Older demo DB schema (missing latest migration) auto-rebuilds even when demo_seeded_at is fresh
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        try:
            max_ver = dconn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            seed_hash_before = dconn.execute(
                "SELECT value FROM settings WHERE key = 'demo_seed_hash'"
            ).fetchone()[0]
            dconn.execute("DELETE FROM schema_migrations WHERE version = ?", (max_ver,))
            dconn.commit()
        finally:
            dconn.close()
        clear_demo_cache()
        r_sales_rebuilt = self.il.get("/sales")
        self.assertEqual(r_sales_rebuilt.status_code, 200)
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        try:
            restored_ver = dconn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            # Stale demo_seed_hash with fresh timestamp also triggers automatic rebuild
            dconn.execute("UPDATE settings SET value = 'stale-seed-hash' WHERE key = 'demo_seed_hash'")
            dconn.commit()
        finally:
            dconn.close()
        self.assertEqual(restored_ver, max_ver)

        clear_demo_cache()
        self.assertEqual(self.il.get("/sales").status_code, 200)
        dconn = sqlite3.connect(os.environ["DEMO_DB_PATH"])
        try:
            restored_hash = dconn.execute(
                "SELECT value FROM settings WHERE key = 'demo_seed_hash'"
            ).fetchone()[0]
        finally:
            dconn.close()
        self.assertEqual(restored_hash, seed_hash_before)

    def test_blocked_endpoints_ntfy_guard_and_exit_preserves_real_session(self):
        self._register_real_owner()
        self.assertEqual(self.hs.get("/demo", follow_redirects=False).status_code, 303)
        self.assertEqual(self.il.get("/demo", follow_redirects=False).status_code, 303)

        # API OCR endpoint returns 403 JSON in Demo Mode
        r_ocr = self.hs.post("/api/receipts/parse")
        self.assertEqual(r_ocr.status_code, 403)
        self.assertTrue(r_ocr.json()["demo_mode"])

        # Blocked Homestead endpoints redirect safely with demo_msg notice
        for method, path, data in (
            ("GET", "/settings/google-drive/connect", None),
            ("POST", "/settings/ntfy/test", {}),
            ("POST", "/settings/restore", {}),
            ("POST", "/settings/password", {"current_password": "x", "new_password": "yyyy"}),
            ("POST", "/settings/members", {"username": "x", "password": "yyyy"}),
            ("POST", "/settings/merchant/create", {"name": "Blocked"}),
            ("POST", "/settings/admin/registration", {"enabled": "1"}),
        ):
            r = (
                self.hs.get(path, follow_redirects=False)
                if method == "GET"
                else self.hs.post(path, data=data, follow_redirects=False)
            )
            self.assertEqual(r.status_code, 303, f"{method} {path}")
            self.assertIn("demo_msg=", r.headers["location"], f"{method} {path}")
            self.assertEqual(r.headers.get("x-demo-mode"), "1")

        # Blocked Iron Ledger endpoints redirect safely with demo_msg notice
        for method, path, data in (
            ("GET", "/zettle/connect", None),
            ("POST", "/zettle/sync", {}),
            ("POST", "/market-day/sync", {}),
            ("GET", "/billing", None),
            ("POST", "/settings/members", {"username": "x", "password": "yyyy"}),
            ("POST", "/settings/merchant/rename", {"name": "Blocked"}),
            ("GET", "/admin", None),
        ):
            r = (
                self.il.get(path, follow_redirects=False)
                if method == "GET"
                else self.il.post(path, data=data, follow_redirects=False)
            )
            self.assertEqual(r.status_code, 303, f"{method} {path}")
            self.assertIn("demo_msg=", r.headers["location"], f"{method} {path}")
            self.assertEqual(r.headers.get("x-demo-mode"), "1")

        # ntfy transport short-circuits without any outbound network call when in demo context
        with patch("shared.ntfy.httpx.Client") as mock_http:
            from shared.db import reset_request_db_context, set_request_db_context

            toks = set_request_db_context(os.environ["DEMO_DB_PATH"], demo_mode=True)
            try:
                ok, detail = send_ntfy_message("https://ntfy.sh", "demo-topic", "Hi", "Body")
            finally:
                reset_request_db_context(toks)
            self.assertFalse(ok)
            self.assertIn("demo mode", detail.lower())
            mock_http.assert_not_called()

        # Exiting demo restores real owner's production session intact on BOTH apps
        r_exit_hs = self.hs.post("/demo/exit", follow_redirects=False)
        self.assertEqual(r_exit_hs.status_code, 303)
        r_after_hs = self.hs.get("/")
        self.assertEqual(r_after_hs.status_code, 200)
        self.assertIsNone(r_after_hs.headers.get("x-demo-mode"))
        self.assertIn("Real Production Flock", r_after_hs.text)

        r_exit_il = self.il.post("/demo/exit", follow_redirects=False)
        self.assertEqual(r_exit_il.status_code, 303)
        self.assertEqual(r_exit_il.headers["location"], "/")
        r_after_il = self.il.get("/inventory")
        self.assertEqual(r_after_il.status_code, 200)
        self.assertIsNone(r_after_il.headers.get("x-demo-mode"))
        self.assertNotIn("Meadowbrook Heritage Farm", r_after_il.text)


if __name__ == "__main__":
    unittest.main()
