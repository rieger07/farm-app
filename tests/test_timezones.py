from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app import app as homestead_app
from homestead.database import (
    add_batch_harvest,
    create_batch_preorder,
    init_db,
    save_batch,
    save_customer,
)
from homestead.db.core import create_user
from homestead.db.notes import add_farm_note_comment, save_farm_note
from homestead.db.workspaces import get_homestead_merchant_timezone
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.merchants import create_invite, create_merchant
from inventory.web import local_tz
from shared.bridge import get_ledger_monthly_sales, get_ledger_sales_summary_by_year
from shared.merchants import add_member, get_merchant_timezone
from shared.tz import (
    active_tz,
    format_local_ts,
    local_date_str,
    local_date_to_utc_iso,
    normalize_timezone,
    timezone_groups_for_select,
    timezone_preview,
    utc_to_local,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


class TimezoneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._prev_env = {
            k: os.environ.get(k)
            for k in (
                "FARM_DB_PATH",
                "FARM_COOKIE_SECURE",
                "INVENTORY_COOKIE_SECURE",
                "APP_TZ",
                "INVENTORY_TZ",
            )
        }
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "tz_test.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        os.environ.pop("APP_TZ", None)
        os.environ.pop("INVENTORY_TZ", None)
        init_db()
        init_inventory_db()

    def tearDown(self):
        for k, val in self._prev_env.items():
            if val is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = val
        self.tmp.cleanup()

    def _register_homestead_owner(
        self,
        username: str = "steve",
        password: str = "secret",
        display_name: str = "Steve",
        tz: str = "",
    ) -> TestClient:
        c = TestClient(homestead_app)
        data = {
            "display_name": display_name,
            "username": username,
            "password": password,
        }
        if tz:
            data["timezone"] = tz
        r = c.post("/register", data=data, follow_redirects=False)
        self.assertEqual(r.status_code, 303)
        return c

    def _login_inventory(self, username: str, password: str = "secret") -> TestClient:
        c = TestClient(inventory_app, follow_redirects=False)
        r = c.post("/login", data={"username": username, "password": password})
        self.assertEqual(r.status_code, 303)
        return c

    def test_shared_tz_validation_and_conversions(self):
        self.assertEqual(normalize_timezone("America/New_York"), "America/New_York")
        self.assertEqual(normalize_timezone("  America/Chicago  "), "America/Chicago")
        self.assertEqual(normalize_timezone("America/Detroit"), "America/Detroit")
        self.assertEqual(normalize_timezone("UTC"), "UTC")

        for bad in ("", "   ", "Mars/Olympus", "../etc/passwd", "/America/New_York", "a\\b", "A" * 65):
            with self.assertRaises(ValueError, msg=f"Expected ValueError for {bad!r}"):
                normalize_timezone(bad)

        # Bare calendar dates stay unchanged; full UTC timestamps convert across midnight boundaries
        self.assertEqual(local_date_str("2026-07-02", "America/New_York"), "2026-07-02")
        self.assertEqual(local_date_str("2026-07-02", "America/Los_Angeles"), "2026-07-02")
        self.assertEqual(local_date_str("2026-07-02T01:30:00", "America/New_York"), "2026-07-01")
        self.assertEqual(local_date_str("2026-07-02T01:30:00", "America/Los_Angeles"), "2026-07-01")
        self.assertEqual(local_date_str("2026-07-02T01:30:00", "UTC"), "2026-07-02")
        self.assertEqual(local_date_str("2026-01-15T04:30:00", "America/New_York"), "2026-01-14")

        # DST-aware timestamp formatting
        self.assertEqual(
            format_local_ts("2026-07-02T01:30:00", "America/New_York", include_year=False),
            "Jul 1 · 9:30 pm",
        )
        self.assertEqual(
            format_local_ts("2026-07-02T01:30:00", "America/Los_Angeles", include_year=False),
            "Jul 1 · 6:30 pm",
        )
        self.assertEqual(
            format_local_ts("2026-07-02T01:30:00", "UTC", include_year=False),
            "Jul 2 · 1:30 am",
        )
        self.assertEqual(
            format_local_ts("2026-01-15T04:30:00", "America/New_York", include_year=True),
            "Jan 14, 2026 · 11:30 pm",
        )

        ny_summer = utc_to_local("2026-07-02T01:30:00Z", "America/New_York")
        self.assertEqual(ny_summer.hour, 21)
        self.assertEqual(ny_summer.minute, 30)

        self.assertEqual(local_date_to_utc_iso(date(2026, 7, 2), "America/New_York"), "2026-07-02T04:00:00")
        self.assertEqual(local_date_to_utc_iso(date(2026, 1, 15), "America/New_York"), "2026-01-15T05:00:00")

        groups = timezone_groups_for_select("America/Detroit")
        self.assertEqual(groups[0][0], "Current Workspace")
        self.assertIn(("America/Detroit", "America/Detroit (Current)"), groups[0][1])

        preview = timezone_preview("America/New_York")
        self.assertEqual(preview["name"], "America/New_York")
        self.assertTrue(preview["abbr"])
        self.assertTrue(preview["offset"].startswith("UTC"))
        self.assertTrue(preview["now_display"])

    def test_cross_app_persistence_validation_and_permissions(self):
        c_hs = self._register_homestead_owner()
        c_hs.post(
            "/settings/members",
            data={
                "username": "helper",
                "display_name": "Helper",
                "password": "secret",
                "role": "manager",
            },
            follow_redirects=False,
        )

        # Update via Homestead Settings -> visible in Iron Ledger
        r_hs = c_hs.post(
            "/settings/timezone",
            data={"timezone": "America/Chicago"},
            follow_redirects=False,
        )
        self.assertEqual(r_hs.status_code, 303)
        self.assertIn("#workspace-timezone", r_hs.headers["location"])
        self.assertEqual(get_homestead_merchant_timezone(1), "America/Chicago")
        self.assertEqual(get_merchant_timezone(1), "America/Chicago")
        self.assertEqual(local_tz(1), ZoneInfo("America/Chicago"))

        c_inv = self._login_inventory("steve")
        inv_settings = c_inv.get("/settings")
        self.assertEqual(inv_settings.status_code, 200)
        self.assertIn('<option value="America/Chicago" selected>', inv_settings.text)

        # Update via Iron Ledger Settings -> visible in Homestead
        r_inv = c_inv.post("/settings/timezone", data={"timezone": "America/Denver"})
        self.assertEqual(r_inv.status_code, 303)
        self.assertIn("#workspace-timezone", r_inv.headers["location"])
        self.assertEqual(get_homestead_merchant_timezone(1), "America/Denver")
        hs_settings = c_hs.get("/settings")
        self.assertIn('<option value="America/Denver" selected>', hs_settings.text)

        # Invalid timezone returns error and preserves previous setting
        bad_hs = c_hs.post(
            "/settings/timezone",
            data={"timezone": "Mars/Olympus"},
            follow_redirects=False,
        )
        self.assertEqual(bad_hs.status_code, 303)
        self.assertIn("Error%3A", bad_hs.headers["location"])
        self.assertEqual(get_merchant_timezone(1), "America/Denver")

        bad_inv = c_inv.post("/settings/timezone", data={"timezone": "Mars/Olympus"})
        self.assertEqual(bad_inv.status_code, 303)
        self.assertIn("Error%3A", bad_inv.headers["location"])
        self.assertEqual(get_merchant_timezone(1), "America/Denver")

        # Non-owner manager cannot change timezone in either app
        c_hs_mgr = TestClient(homestead_app)
        c_hs_mgr.post("/login", data={"username": "helper", "password": "secret"}, follow_redirects=False)
        self.assertEqual(
            c_hs_mgr.post(
                "/settings/timezone",
                data={"timezone": "UTC"},
                follow_redirects=False,
            ).status_code,
            403,
        )

        c_inv_mgr = self._login_inventory("helper")
        r_mgr_inv = c_inv_mgr.post("/settings/timezone", data={"timezone": "UTC"})
        self.assertEqual(r_mgr_inv.status_code, 303)
        self.assertEqual(r_mgr_inv.headers["location"], "/inventory")
        self.assertEqual(get_merchant_timezone(1), "America/Denver")

    def test_homestead_utc_evening_rendering_and_notes(self):
        c_hs = self._register_homestead_owner(tz="America/New_York")

        bid = save_batch(
            {
                "name": "Summer Broilers",
                "species": "chicken chicks",
                "quantity": 10,
                "start_date": "2026-06-01",
                "days_to_birth": 0,
                "weeks_to_proc": 8,
                "feed_total": 100.0,
            },
            user_id=1,
        )
        cid = save_customer(1, name="Alice Buyer", phone="555-0100")

        # One harvest with bare YYYY-MM-DD paid_at and one with a full UTC ISO paid_at
        h_bare_id = add_batch_harvest(bid, "2026-07-02", 1, 5.0, 0.0)
        h_utc_id = add_batch_harvest(bid, "2026-07-01", 1, 4.5, 0.0)
        po_id = create_batch_preorder(bid, 1, cid, quantity=2, status="waitlist", deposit_paid=20.0)["id"]
        nid = save_farm_note(
            1,
            title="Evening Coop SOP",
            body="- [ ] Check waterer\nLock coop doors",
            category="sop",
            actor_id=1,
        )
        com_id = add_farm_note_comment(1, nid, "Waterer filled", author_id=1)

        with get_connection() as conn:
            conn.execute(
                "UPDATE farm_notes SET created_at = ?, updated_at = ? WHERE id = ?",
                ("2026-07-02T01:30:00", "2026-07-02T01:30:00", nid),
            )
            conn.execute(
                "UPDATE farm_note_comments SET created_at = ? WHERE id = ?",
                ("2026-07-02T01:30:00", com_id),
            )
            conn.execute(
                "UPDATE batch_preorders SET created_at = ? WHERE id = ?",
                ("2026-07-02T01:30:00", po_id),
            )
            conn.execute(
                "UPDATE batch_harvests SET customer_id = ?, payment_status = 'paid', pickup_status = 'picked_up', paid_at = ? WHERE id = ?",
                (cid, "2026-07-02", h_bare_id),
            )
            conn.execute(
                "UPDATE batch_harvests SET customer_id = ?, payment_status = 'paid', pickup_status = 'picked_up', paid_at = ? WHERE id = ?",
                (cid, "2026-07-02T01:30:00", h_utc_id),
            )
            conn.commit()

        fixed_utc = datetime(2026, 7, 2, 1, 30, 0, tzinfo=timezone.utc)
        with (
            patch("shared.tz.local_now", side_effect=lambda tz=None: fixed_utc.astimezone(active_tz(tz))),
            patch("homestead.db.notes._now_utc_iso", return_value="2026-07-02T01:30:00"),
        ):
            # America/New_York: 2026-07-02 01:30 UTC == Jul 1, 2026 9:30 pm EDT
            radar_html = c_hs.get("/").text
            self.assertIn('value="2026-07-01"', radar_html)
            self.assertNotIn('value="2026-07-02"', radar_html)

            eggs_html = c_hs.get("/eggs").text
            self.assertIn('value="2026-07-01"', eggs_html)

            notes_html = c_hs.get("/notes").text
            self.assertIn("Jul 1 · 9:30 pm", notes_html)
            self.assertNotIn("2026-07-02 01:30", notes_html)

            tog = c_hs.post(f"/api/notes/{nid}/checklist/0/toggle")
            self.assertEqual(tog.status_code, 200)
            self.assertEqual(tog.json()["updated_at_short"], "Jul 1 · 9:30 pm")

            po_html = c_hs.get(f"/batches/{bid}/preorders").text
            self.assertIn("2026-07-01", po_html)
            self.assertNotIn("<td><small class=\"muted\">2026-07-02</small></td>", po_html)

            cust_html = c_hs.get(f"/customers?selected={cid}").text
            self.assertIn("2026-07-01", cust_html)
            self.assertIn("2026-07-02", cust_html)  # bare YYYY-MM-DD preserved

            tally_html = c_hs.get(f"/batches/{bid}/harvest").text
            m = re.search(r'<script id="tally-init" type="application/json">(.*?)</script>', tally_html, re.S)
            self.assertIsNotNone(m)
            tally_entries = {e["id"]: e for e in json.loads(m.group(1))["entries"]}
            self.assertEqual(tally_entries[h_bare_id]["paid_at"], "2026-07-02")
            self.assertEqual(tally_entries[h_utc_id]["paid_at"], "2026-07-01")

            # Switch to America/Los_Angeles: Jul 1 6:30 pm PDT
            c_hs.post("/settings/timezone", data={"timezone": "America/Los_Angeles"}, follow_redirects=False)
            self.assertIn("Jul 1 · 6:30 pm", c_hs.get("/notes").text)

            # Switch to UTC: Jul 2 1:30 am & today_iso == 2026-07-02
            c_hs.post("/settings/timezone", data={"timezone": "UTC"}, follow_redirects=False)
            self.assertIn("Jul 2 · 1:30 am", c_hs.get("/notes").text)
            self.assertIn('value="2026-07-02"', c_hs.get("/").text)
            self.assertIn('value="2026-07-02"', c_hs.get("/eggs").text)

    def test_iron_ledger_multi_tenant_isolation(self):
        u_a = create_user("owner_ny", "secret", display_name="Owner NY", is_admin=False)
        u_b = create_user("owner_la", "secret", display_name="Owner LA", is_admin=False)
        mid_a = create_merchant("East Farm", owner_user_id=u_a["id"], timezone="America/New_York")
        mid_b = create_merchant("West Farm", owner_user_id=u_b["id"], timezone="America/Los_Angeles")

        # 2026-07-02T05:30:00 UTC == Jul 2 1:30 am EDT (NY) / Jul 1 10:30 pm PDT (LA)
        with get_connection() as conn:
            for mid in (mid_a, mid_b):
                cur_sku = conn.execute(
                    """
                    INSERT INTO skus (
                        merchant_id, zettle_product_uuid, zettle_variant_uuid,
                        sku_code, name, price_cents, active, updated_at
                    ) VALUES (?, ?, '', ?, 'Eggs', 600, 1, '2026-07-01T00:00:00')
                    """,
                    (mid, f"prod-{mid}", f"EGG-{mid}"),
                )
                sku_id = int(cur_sku.lastrowid)
                cur_sale = conn.execute(
                    """
                    INSERT INTO sales (
                        merchant_id, source, external_id, occurred_at,
                        total_cents, payment_type, status, created_at
                    ) VALUES (?, 'cash', ?, '2026-07-02T05:30:00', 600, 'cash', 'completed', '2026-07-02T05:30:00')
                    """,
                    (mid, f"sale-{mid}"),
                )
                sale_id = int(cur_sale.lastrowid)
                conn.execute(
                    "INSERT INTO sale_items (sale_id, sku_id, name_snapshot, quantity, unit_price_cents) VALUES (?, ?, 'Eggs', 1, 600)",
                    (sale_id, sku_id),
                )
            conn.commit()

        c_a = self._login_inventory("owner_ny")
        ny_jul2 = c_a.get("/sales?period=day&date=2026-07-02")
        self.assertEqual(ny_jul2.status_code, 200)
        self.assertIn("1:30 am", ny_jul2.text)
        self.assertIn("1 transaction", ny_jul2.text)
        ny_jul1 = c_a.get("/sales?period=day&date=2026-07-01")
        self.assertIn("0 transactions", ny_jul1.text)

        c_b = self._login_inventory("owner_la")
        la_jul1 = c_b.get("/sales?period=day&date=2026-07-01")
        self.assertEqual(la_jul1.status_code, 200)
        self.assertIn("10:30 pm", la_jul1.text)
        self.assertIn("1 transaction", la_jul1.text)
        la_jul2 = c_b.get("/sales?period=day&date=2026-07-02")
        self.assertIn("0 transactions", la_jul2.text)

    def test_bridge_year_and_month_boundary(self):
        u = create_user("bridge_owner", "secret", display_name="Bridge", is_admin=False)
        mid = create_merchant("Bridge Farm", owner_user_id=u["id"], timezone="America/New_York")
        with get_connection() as conn:
            conn.execute(
                """
                INSERT INTO sales (
                    merchant_id, source, external_id, occurred_at,
                    total_cents, payment_type, status, created_at
                ) VALUES (?, 'cash', 'nye-sale', '2026-01-01T02:00:00', 4500, 'cash', 'completed', '2026-01-01T02:00:00')
                """,
                (mid,),
            )
            conn.commit()

        # 2026-01-01T02:00:00 UTC is 2025-12-31 9:00 PM EST in America/New_York
        sum_2025 = get_ledger_sales_summary_by_year(mid, tax_year=2025)
        sum_2026 = get_ledger_sales_summary_by_year(mid, tax_year=2026)
        self.assertEqual(sum_2025["total_dollars"], 45.0)
        self.assertEqual(sum_2025["sale_count"], 1)
        self.assertEqual(sum_2026["total_dollars"], 0.0)
        self.assertEqual(sum_2026["sale_count"], 0)
        self.assertEqual(get_ledger_monthly_sales(mid, year=2025), {"2025-12": 45.0})
        self.assertEqual(get_ledger_monthly_sales(mid, year=2026), {})

        # In UTC it belongs to 2026 / 2026-01
        with get_connection() as conn:
            conn.execute("UPDATE merchants SET timezone = 'UTC' WHERE id = ?", (mid,))
            conn.commit()
        sum_2025_utc = get_ledger_sales_summary_by_year(mid, tax_year=2025)
        sum_2026_utc = get_ledger_sales_summary_by_year(mid, tax_year=2026)
        self.assertEqual(sum_2025_utc["total_dollars"], 0.0)
        self.assertEqual(sum_2025_utc["sale_count"], 0)
        self.assertEqual(sum_2026_utc["total_dollars"], 45.0)
        self.assertEqual(sum_2026_utc["sale_count"], 1)
        self.assertEqual(get_ledger_monthly_sales(mid, year=2025), {})
        self.assertEqual(get_ledger_monthly_sales(mid, year=2026), {"2026-01": 45.0})

    def test_detect_button_static_asset_and_sw(self):
        c_hs = self._register_homestead_owner()
        c_inv = self._login_inventory("steve")

        for label, client in (("homestead", c_hs), ("inventory", c_inv)):
            settings_resp = client.get("/settings")
            self.assertEqual(settings_resp.status_code, 200, label)
            self.assertIn("Detect my timezone", settings_resp.text, label)
            self.assertIn("detectWorkspaceTimezone", settings_resp.text, label)
            self.assertIn("tz_detect.js", settings_resp.text, label)

            js_resp = client.get("/shared-static/tz_detect.js")
            self.assertEqual(js_resp.status_code, 200, label)
            self.assertEqual(js_resp.headers.get("cache-control"), "no-cache", label)

        sw = (REPO_ROOT / "inventory/static/sw.js").read_text(encoding="utf-8")
        self.assertIn("'/shared-static/tz_detect.js'", sw)

    def test_auto_timezone_homestead_register(self):
        c_hs = self._register_homestead_owner(username="chi_user", tz="America/Chicago")
        self.assertEqual(get_homestead_merchant_timezone(1), "America/Chicago")
        self.assertIn('<option value="America/Chicago" selected>', c_hs.get("/settings").text)

    def test_auto_timezone_iron_ledger_first_run(self):
        c_inv = TestClient(inventory_app, follow_redirects=False)
        r = c_inv.post(
            "/login",
            data={
                "username": "den_owner",
                "password": "secret",
                "merchant_name": "Prairie Stand",
                "display_name": "Den",
                "timezone": "America/Denver",
            },
        )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(get_merchant_timezone(1), "America/Denver")

    def test_auto_timezone_iron_ledger_invite(self):
        token = create_invite(merchant_id=None, default_merchant_name="Coast Farm")
        c_inv = TestClient(inventory_app, follow_redirects=False)
        r = c_inv.post(
            f"/invite/{token}",
            data={
                "username": "coast_owner",
                "password": "secret",
                "display_name": "Coast",
                "merchant_name": "Coast Farm",
                "timezone": "America/Los_Angeles",
            },
        )
        self.assertEqual(r.status_code, 303)
        self.assertEqual(get_merchant_timezone(1), "America/Los_Angeles")


if __name__ == "__main__":
    unittest.main()
