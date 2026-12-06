import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from inventory.db import get_connection
from inventory.seed import seed


class WebTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        os.environ["FARM_DB_PATH"] = os.path.join(self._dir.name, "t.db")
        self.mid = seed()
        from inventory.app import app

        self.app = app

    def tearDown(self):
        self._dir.cleanup()

    def client(self, user):
        c = TestClient(self.app, follow_redirects=False)
        r = c.post("/login", data={"username": user, "password": "honey1234"})
        self.assertEqual(r.status_code, 303)
        return c

    def test_login_required(self):
        c = TestClient(self.app, follow_redirects=False)
        self.assertEqual(c.get("/inventory").headers["location"], "/login")
        self.assertEqual(c.post("/api/cash-sale", json={}).status_code, 401)
        bad = c.post("/login", data={"username": "zach", "password": "nope"})
        self.assertEqual(bad.status_code, 401)

    def test_owner_pages_render(self):
        c = self.client("zach")
        self.assertEqual(c.get("/").headers["location"], "/inventory")
        inv = c.get("/inventory")
        self.assertEqual(inv.status_code, 200)
        self.assertIn("Wildflower honey", inv.text)
        self.assertIn("Low stock", inv.text)
        for url in ("/sales", "/sales?period=week", "/sales?source=cash", "/quick-sale"):
            self.assertEqual(c.get(url).status_code, 200, url)

    def test_staff_lands_on_quick_sale_only(self):
        c = self.client("marty")
        self.assertEqual(c.get("/").headers["location"], "/quick-sale")
        self.assertEqual(c.get("/inventory").headers["location"], "/quick-sale")
        self.assertEqual(c.get("/sales").headers["location"], "/quick-sale")
        page = c.get("/quick-sale")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn('href="/inventory"', page.text)

    def test_cash_sale_updates_stock_and_is_idempotent(self):
        c = self.client("marty")
        conn = get_connection()
        sku = conn.execute("SELECT id, price_cents FROM skus WHERE sku_code='CH-200'").fetchone()
        before = conn.execute("SELECT SUM(delta) FROM stock_ledger WHERE sku_id=?", (sku["id"],)).fetchone()[0]
        body = {"client_uuid": "abc-123", "cash_received_cents": 2000,
                "items": [{"sku_id": sku["id"], "quantity": 2}]}
        r1 = c.post("/api/cash-sale", json=body).json()
        r2 = c.post("/api/cash-sale", json=body).json()
        self.assertEqual(r1["total_cents"], 2 * sku["price_cents"])
        self.assertFalse(r1["duplicate"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r1["sale_id"], r2["sale_id"])
        after = conn.execute("SELECT SUM(delta) FROM stock_ledger WHERE sku_id=?", (sku["id"],)).fetchone()[0]
        self.assertEqual(after, before - 2)
        conn.close()

    def test_sale_never_blocked_by_stock(self):
        c = self.client("zach")
        conn = get_connection()
        sku = conn.execute("SELECT id FROM skus WHERE sku_code='CH-200'").fetchone()["id"]
        conn.close()
        r = c.post("/api/cash-sale", json={"client_uuid": "big", "items": [{"sku_id": sku, "quantity": 500}]})
        self.assertEqual(r.status_code, 200)
        self.assertIn("Count needed", c.get("/inventory").text)

    def test_invalid_sale_rejected(self):
        c = self.client("zach")
        r = c.post("/api/cash-sale", json={"client_uuid": "e", "items": []})
        self.assertEqual(r.status_code, 400)
        r = c.post("/api/cash-sale", json={"client_uuid": "e2", "items": [{"sku_id": 99999, "quantity": 1}]})
        self.assertEqual(r.status_code, 400)

    def test_first_run_onboarding(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["FARM_DB_PATH"] = os.path.join(d, "fresh.db")
            from inventory.db import init_inventory_db

            init_inventory_db()
            c = TestClient(self.app, follow_redirects=False)
            self.assertIn("Set up your workspace", c.get("/login").text)
            r = c.post(
                "/login",
                data={
                    "merchant_name": "Rieger Farms",
                    "display_name": "Steve",
                    "username": "steve",
                    "password": "password123",
                },
            )
            self.assertEqual(r.status_code, 303)
            inv = c.get("/inventory")
            self.assertEqual(inv.status_code, 200)
            self.assertIn("Rieger Farms", inv.text)

    def test_stock_update_and_member_management(self):
        c = self.client("zach")
        # Default stock update action starts as 'restock' (+ units)
        inv_html = c.get("/inventory").text
        self.assertIn('<option value="restock" selected>', inv_html)
        self.assertIn('const defaultStockMode = "restock";', inv_html)
        settings_html = c.get("/settings").text
        self.assertIn('action="/settings/inventory-defaults"', settings_html)
        self.assertIn('<option value="restock" selected>', settings_html)

        # Updating default to 'set' persists to both Settings and Inventory modal
        r_def = c.post(
            "/settings/inventory-defaults",
            data={"default_stock_mode": "set"},
            follow_redirects=False,
        )
        self.assertEqual(r_def.status_code, 303)
        inv_set = c.get("/inventory").text
        self.assertIn('<option value="set" selected>', inv_set)
        self.assertIn('const defaultStockMode = "set";', inv_set)

        # Invalid mode is rejected without overwriting stored preference
        r_bad = c.post(
            "/settings/inventory-defaults",
            data={"default_stock_mode": "bogus"},
            follow_redirects=False,
        )
        self.assertEqual(r_bad.status_code, 303)
        self.assertIn("Error", r_bad.headers["location"])
        self.assertIn('const defaultStockMode = "set";', c.get("/inventory").text)

        # Switch back to 'restock'
        c.post("/settings/inventory-defaults", data={"default_stock_mode": "restock"})
        self.assertIn('const defaultStockMode = "restock";', c.get("/inventory").text)

        conn = get_connection()
        sku = conn.execute("SELECT id FROM skus WHERE sku_code='CH-200'").fetchone()["id"]
        conn.close()

        # Set exact count to 50 and threshold to 15
        r = c.post(
            "/inventory/stock",
            data={
                "sku_id": sku,
                "mode": "set",
                "quantity": 50,
                "low_stock_threshold": 15,
                "note": "Counted shelf",
            },
        )
        self.assertEqual(r.status_code, 303)
        conn = get_connection()
        on_hand = conn.execute("SELECT SUM(delta) FROM stock_ledger WHERE sku_id=?", (sku,)).fetchone()[0]
        thresh = conn.execute("SELECT low_stock_threshold FROM skus WHERE id=?", (sku,)).fetchone()[0]
        conn.close()
        self.assertEqual((on_hand, thresh), (50, 15))

        # Restock +10
        c.post(
            "/inventory/stock",
            data={"sku_id": sku, "mode": "restock", "quantity": 10, "low_stock_threshold": 15},
        )
        conn = get_connection()
        on_hand = conn.execute("SELECT SUM(delta) FROM stock_ledger WHERE sku_id=?", (sku,)).fetchone()[0]
        conn.close()
        self.assertEqual(on_hand, 60)

        # Add a new staff member from settings and verify they can log in
        r = c.post(
            "/settings/members",
            data={
                "username": "helper1",
                "display_name": "Market Helper",
                "password": "helperpass",
                "role": "staff",
            },
        )
        self.assertEqual(r.status_code, 303)
        helper_client = TestClient(self.app, follow_redirects=False)
        login_res = helper_client.post(
            "/login", data={"username": "helper1", "password": "helperpass"}
        )
        self.assertEqual(login_res.status_code, 303)
        self.assertEqual(helper_client.get("/").headers["location"], "/quick-sale")
        self.assertEqual(helper_client.get("/admin").status_code, 303)

    def test_super_admin_tenants_invites_and_workspace_switcher(self):
        # zach is the first user in seed(), so zach has is_admin=1
        admin = self.client("zach")
        admin_page = admin.get("/admin")
        self.assertEqual(admin_page.status_code, 200)
        self.assertIn("Tenants &amp; Onboarding", admin_page.text)

        # 1. Create a second tenant directly via /admin/merchants/create
        r = admin.post(
            "/admin/merchants/create",
            data={
                "merchant_name": "Zach's Bees",
                "owner_username": "zach2",
                "owner_display_name": "Zach Owner",
                "owner_password": "secret99",
            },
        )
        self.assertEqual(r.status_code, 303)
        self.assertIn("Zach&#39;s Bees", admin.get("/admin").text)

        # 2. Switch active workspace as Super Admin
        conn = get_connection()
        new_mid = conn.execute(
            "SELECT id FROM merchants WHERE name = ?", ("Zach's Bees",)
        ).fetchone()["id"]
        conn.close()
        sw = admin.post(
            "/switch-merchant",
            data={"merchant_id": new_mid, "next_url": "/inventory"},
        )
        self.assertEqual(sw.status_code, 303)
        self.assertIn("Zach&#39;s Bees", admin.get("/inventory").text)

        # 3. Generate a one-time invite link for a brand-new tenant
        inv_res = admin.post(
            "/admin/invites/create",
            data={
                "target_merchant_id": "",
                "role": "owner",
                "default_merchant_name": "Clover Hill Honey",
                "note": "For new vendor",
                "days_valid": 7,
            },
        )
        self.assertEqual(inv_res.status_code, 303)
        loc = inv_res.headers["location"]
        token = loc.split("invite_token=")[1]

        # Redeem the one-time invite link as a new user
        anon = TestClient(self.app, follow_redirects=False)
        self.assertEqual(anon.get(f"/invite/{token}").status_code, 200)
        redeem = anon.post(
            f"/invite/{token}",
            data={
                "merchant_name": "Clover Hill Honey",
                "display_name": "Clover Vendor",
                "username": "clover",
                "password": "clover123",
            },
        )
        self.assertEqual(redeem.status_code, 303)
        self.assertIn("Clover Hill Honey", anon.get("/inventory").text)

        # Reusing the same one-time invite link must fail with 404/400
        self.assertEqual(anon.get(f"/invite/{token}").status_code, 404)
        self.assertEqual(
            anon.post(
                f"/invite/{token}",
                data={
                    "merchant_name": "Again",
                    "username": "again",
                    "password": "again123",
                },
            ).status_code,
            400,
        )

        # 4. Generate a staff invite link for an existing tenant (Marty flow)
        staff_inv = admin.post(
            "/admin/invites/create",
            data={
                "target_merchant_id": str(new_mid),
                "role": "staff",
                "note": "For Marty",
                "days_valid": 7,
            },
        )
        staff_token = staff_inv.headers["location"].split("invite_token=")[1]
        marty2 = TestClient(self.app, follow_redirects=False)
        self.assertEqual(
            marty2.post(
                f"/invite/{staff_token}",
                data={
                    "display_name": "Marty Stall",
                    "username": "marty_stall",
                    "password": "stall123",
                },
            ).status_code,
            303,
        )
        self.assertEqual(marty2.get("/").headers["location"], "/quick-sale")

    def test_sales_ranges_accordion_and_csv(self):
        import csv
        import io
        from datetime import datetime, timedelta

        c = self.client("zach")
        # Ring a cash sale now so there is a sale with detail to expand.
        conn = get_connection()
        sku = conn.execute("SELECT id FROM skus WHERE sku_code='CL-250'").fetchone()["id"]
        conn.close()
        c.post("/api/cash-sale", json={"client_uuid": "csv-1", "cash_received_cents": 2000,
                                       "items": [{"sku_id": sku, "quantity": 2}]})
        page = c.get("/sales?period=today")
        self.assertEqual(page.status_code, 200)
        self.assertIn('<details class="sale">', page.text)
        self.assertIn("2 × Clover honey", page.text)
        self.assertIn("Change given", page.text)  # cash received $20 vs $18 total
        self.assertIn("Today", page.text)

        for url in ("/sales?period=yesterday", "/sales?period=month", "/sales?period=week&limit=50"):
            self.assertEqual(c.get(url).status_code, 200, url)

        # Custom range, including a reversed one and a garbage one (falls back, no crash)
        from inventory.app import local_tz
        today = datetime.now(local_tz()).date()
        a, b = (today - timedelta(days=45)).isoformat(), today.isoformat()
        long = c.get(f"/sales?period=custom&from={a}&to={b}")
        self.assertEqual(long.status_code, 200)
        self.assertIn("Sales by week", long.text)  # >31 days groups by week
        self.assertEqual(c.get(f"/sales?period=custom&from={b}&to={a}").status_code, 200)
        self.assertEqual(c.get("/sales?period=custom&from=nope&to=").status_code, 200)

        # CSV: one row per line item, same range semantics, formula-safe
        resp = c.get(f"/sales/export.csv?period=custom&from={a}&to={b}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["content-type"])
        self.assertIn("ironledger-sales-", resp.headers["content-disposition"])
        rows = list(csv.DictReader(io.StringIO(resp.text)))
        self.assertTrue(rows)
        mine = [r for r in rows if r["item"] == "Clover honey · 250 g jar" and r["quantity"] == "2"]
        self.assertEqual(len(mine), 1)
        self.assertEqual((mine[0]["line_subtotal"], mine[0]["sale_total"]), ("18.00", "18.00"))
        self.assertEqual((mine[0]["source"], mine[0]["payment_type"]), ("cash", "cash"))
        only_cash = c.get("/sales/export.csv?period=week&source=cash").text
        self.assertNotIn(",zettle,", only_cash)

        # Staff cannot export
        marty = self.client("marty")
        self.assertEqual(marty.get("/sales/export.csv").status_code, 303)

    def test_branding_and_inventory_cards(self):
        c = self.client("zach")
        inv = c.get("/inventory").text
        self.assertIn("iron ledger", inv)
        self.assertNotIn("hive", inv.lower())
        self.assertIn("desktop-table", inv)
        self.assertIn("mobile-cards", inv)
        self.assertIn("inv-card", inv)
        self.assertIn("Needs attention", inv)

        # Zero-stock item with empty sku_code should show Out of stock, no stray leading dot,
        # and sort ahead of In stock items.
        conn = get_connection()
        conn.execute(
            "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,"
            " name, variant_name, sku_code, category, price_cents, updated_at)"
            " VALUES (?, 'z-empty', 'z-empty-v', 'Beeswax Candle', '6in', '', 'Candles', 500, '2026-11-14')",
            (self.mid,),
        )
        conn.commit()
        conn.close()
        inv2 = c.get("/inventory").text
        self.assertIn("Out of stock", inv2)
        self.assertIn("<small>6in</small>", inv2)
        self.assertNotIn("· 6in", inv2.split("6in · Candles")[0])
        self.assertLess(inv2.index("Beeswax Candle"), inv2.index("Wildflower honey"))

    def test_stock_history_endpoint_and_pwa_assets(self):
        c = self.client("zach")
        conn = get_connection()
        sku_id = conn.execute("SELECT id FROM skus LIMIT 1").fetchone()[0]
        conn.close()
        r_set = c.post("/inventory/stock", data={"sku_id": str(sku_id), "mode": "set", "quantity": "12", "note": "Shelf count"}, follow_redirects=False)
        self.assertEqual(r_set.status_code, 303)
        hist = c.get(f"/api/stock/{sku_id}/history")
        self.assertEqual(hist.status_code, 200)
        entries = hist.json()["entries"]
        self.assertTrue(any(e["note"] == "Shelf count" and "local_time" in e for e in entries))

        qs = c.get("/quick-sale").text
        self.assertIn('"on_hand":', qs)

        self.assertEqual(c.get("/manifest.webmanifest").status_code, 200)
        self.assertEqual(c.get("/static/icon-192.png").status_code, 200)
        self.assertEqual(c.get("/static/icon-512.png").status_code, 200)

        staff = self.client("marty")
        r_staff = staff.get(f"/api/stock/{sku_id}/history", follow_redirects=False)
        self.assertEqual(r_staff.status_code, 403)

    def test_hide_sku_from_quick_sale(self):
        c = self.client("zach")
        conn = get_connection()
        row = conn.execute("SELECT id, name FROM skus LIMIT 1").fetchone()
        conn.close()
        sku_id, sku_name = row["id"], row["name"]

        self.assertIn(f'"id": {sku_id},', c.get("/quick-sale").text)
        r_hide = c.post(
            "/inventory/stock",
            data={"sku_id": str(sku_id), "mode": "set", "quantity": "5", "quick_sale_present": "1"},
            follow_redirects=False,
        )
        self.assertEqual(r_hide.status_code, 303)
        self.assertNotIn(f'"id": {sku_id},', c.get("/quick-sale").text)
        self.assertIn("Hidden from Quick Sale", c.get("/inventory").text)

        c.post(
            "/inventory/stock",
            data={"sku_id": str(sku_id), "mode": "set", "quantity": "5", "quick_sale_present": "1", "show_in_quick_sale": "1"},
            follow_redirects=False,
        )
        self.assertIn(f'"id": {sku_id},', c.get("/quick-sale").text)

    def test_onboarding_tour_assets_and_button(self):
        c = self.client("zach")
        inv = c.get("/inventory").text
        self.assertIn("startIronLedgerTour", inv)
        self.assertIn("tour.js", inv)
        self.assertEqual(c.get("/static/tour.js").status_code, 200)

        staff = self.client("marty")
        self.assertNotIn("? Tour", staff.get("/quick-sale").text)

    def test_sell_by_lb_whole_bird_and_bulk(self):
        c = self.client("zach")
        conn = get_connection()
        conn.execute(
            "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,"
            " name, variant_name, sku_code, category, price_cents, updated_at)"
            " VALUES (?, 'z-chk', 'z-chk-v', 'Whole Chicken', '', 'CHK', 'Poultry', 550, '2026-11-16')",
            (self.mid,),
        )
        chk_id = conn.execute("SELECT id FROM skus WHERE sku_code='CHK'").fetchone()[0]
        conn.execute(
            "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,"
            " name, variant_name, sku_code, category, price_cents, updated_at)"
            " VALUES (?, 'z-beef', 'z-beef-v', 'Ground Beef', '', 'BEF', 'Beef', 800, '2026-11-16')",
            (self.mid,),
        )
        beef_id = conn.execute("SELECT id FROM skus WHERE sku_code='BEF'").fetchone()[0]
        conn.commit()
        conn.close()

        c.post("/inventory/stock", data={
            "sku_id": str(chk_id), "mode": "set", "quantity": "25",
            "low_stock_threshold": "5", "sell_mode": "lb_stock_unit",
            "quick_sale_present": "1", "show_in_quick_sale": "1",
        }, follow_redirects=False)
        c.post("/inventory/stock", data={
            "sku_id": str(beef_id), "mode": "set", "quantity": "10.5",
            "low_stock_threshold": "3", "sell_mode": "lb_stock_lb",
            "quick_sale_present": "1", "show_in_quick_sale": "1",
        }, follow_redirects=False)

        inv = c.get("/inventory").text
        self.assertIn("/lb", inv)
        self.assertIn("10.5", inv)
        qs = c.get("/quick-sale").text
        self.assertIn("weightm", qs)
        self.assertIn('"sell_mode": "lb_stock_unit"', qs)

        r = c.post("/api/cash-sale", json={
            "client_uuid": "lb-sale-1",
            "items": [
                {"sku_id": chk_id, "quantity": 4.85},
                {"sku_id": chk_id, "quantity": 5.15},
                {"sku_id": beef_id, "quantity": 2.25},
            ],
        })
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["total_cents"], round(550 * 4.85) + round(550 * 5.15) + round(800 * 2.25))

        from inventory.stock import list_stock
        by_id = {s["id"]: s for s in list_stock(self.mid)}
        self.assertEqual(by_id[chk_id]["on_hand"], 23)
        self.assertEqual(by_id[beef_id]["on_hand"], 8.25)

        csv_text = c.get("/sales/export.csv?period=all").text
        self.assertIn(",4.85,", csv_text)
        self.assertIn(",2.25,", csv_text)

    def test_stripe_webhook_2025_plus_payload(self):
        from inventory.billing import get_subscription, process_webhook_event, upsert_subscription

        upsert_subscription(
            self.mid, status="trialing", plan_key="monthly",
            stripe_customer_id="cus_1", stripe_subscription_id="sub_1",
        )
        res_inv = process_webhook_event({
            "type": "invoice.paid",
            "data": {"object": {
                "customer": None,
                "parent": {"subscription_details": {"subscription": "sub_1"}},
                "lines": {"data": [{"period": {"end": 1800000000}}]},
            }},
        })
        self.assertEqual(res_inv, {"handled": True, "action": "activated"})

        res_sub = process_webhook_event({
            "type": "customer.subscription.updated",
            "data": {"object": {
                "id": "sub_1",
                "customer": "cus_1",
                "status": "active",
                "items": {"data": [{"current_period_end": 1800000000}]},
            }},
        })
        self.assertEqual(res_sub, {"handled": True, "action": "updated_active"})
        self.assertTrue(get_subscription(self.mid)["current_period_end"])

        # Login page shows /signup link only when Stripe billing is configured
        from fastapi.testclient import TestClient
        from inventory.app import app
        anon = TestClient(app)
        self.assertNotIn('href="/signup"', anon.get("/login").text)
        os.environ["STRIPE_SECRET_KEY"] = "sk_test_123"
        os.environ["STRIPE_PRICE_MONTHLY"] = "price_123"
        try:
            self.assertIn('href="/signup"', anon.get("/login").text)
        finally:
            os.environ.pop("STRIPE_SECRET_KEY", None)
            os.environ.pop("STRIPE_PRICE_MONTHLY", None)

    def test_contact_api_honeypot_and_resend(self):
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from inventory.app import app

        anon = TestClient(app)
        # Honeypot silently succeeds without calling Resend
        with patch("inventory.routes.auth._send_resend_email") as mock_send:
            r_bot = anon.post("/api/contact", json={
                "name": "Bot", "email": "bot@example.com", "message": "spam", "website": "http://spam",
            })
            self.assertEqual(r_bot.status_code, 200)
            mock_send.assert_not_called()

        # Validation rejects missing fields
        r_bad = anon.post("/api/contact", json={"name": "", "email": "bad", "message": ""})
        self.assertEqual(r_bad.status_code, 400)

        # Valid submission calls Resend helper
        with patch("inventory.routes.auth._send_resend_email") as mock_send:
            r_ok = anon.post("/api/contact", json={
                "name": "Alice", "email": "alice@example.com",
                "engagement": "C2C / B2B Contracting", "message": "Need backend help.",
            })
            self.assertEqual(r_ok.status_code, 200)
            mock_send.assert_called_once()

    def test_fees_payment_split_insights_quicksale_and_settings(self):
        from datetime import datetime, timezone
        from inventory.db import get_connection
        from inventory.stock import set_stock_count

        c = self.client("zach")
        # Create a regular product (stock=1 -> will sell out) and a fee item ("Card charge")
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        conn = get_connection()
        try:
            honey_id = int(conn.execute(
                "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid, name, category, price_cents, updated_at)"
                " VALUES (1, 'prod-whiskey-honey', '', 'Whiskey Honey', 'Honey', 1500, ?)",
                (now_iso,),
            ).lastrowid)
            fee_id = int(conn.execute(
                "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid, name, category, price_cents, updated_at)"
                " VALUES (1, 'prod-card-charge', '', 'Card charge', 'Fees', 75, ?)",
                (now_iso,),
            ).lastrowid)
            conn.commit()
        finally:
            conn.close()
        set_stock_count(1, honey_id, 1)

        # Mark "Card charge" as fee/non-inventory in Settings
        r_type = c.post("/settings/item-type", data={"sku_id": str(fee_id), "item_type": "fee"}, follow_redirects=False)
        self.assertEqual(r_type.status_code, 303)
        inv_html = c.get("/inventory").text
        self.assertIn("Whiskey Honey", inv_html)
        self.assertNotIn("Card charge", inv_html)

        # Record a Zettle card sale with 1 x Whiskey Honey + 1 x Card charge, and a Zettle cash sale
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        from inventory.sync import import_purchase
        conn = get_connection()
        try:
            honey_uuid = conn.execute("SELECT zettle_product_uuid FROM skus WHERE id = ?", (honey_id,)).fetchone()[0]
            fee_uuid = conn.execute("SELECT zettle_product_uuid FROM skus WHERE id = ?", (fee_id,)).fetchone()[0]
            import_purchase(conn, 1, {
                "purchaseUUID": "p-card-1",
                "timestamp": now_iso + "+00:00",
                "amount": 1575,
                "payments": [{"type": "IZETTLE_CARD"}],
                "products": [
                    {"productUuid": honey_uuid, "variantUuid": "", "name": "Whiskey Honey", "quantity": "1", "unitPrice": 1500},
                    {"productUuid": fee_uuid, "variantUuid": "", "name": "Card charge", "quantity": "1", "unitPrice": 75},
                ],
            }, "2020-01-01T00:00:00")
            import_purchase(conn, 1, {
                "purchaseUUID": "p-cash-1",
                "timestamp": now_iso + "+00:00",
                "amount": 1500,
                "payments": [{"type": "CASH"}],
                "products": [
                    {"productUuid": honey_uuid, "variantUuid": "", "name": "Whiskey Honey", "quantity": "1", "unitPrice": 1500},
                ],
            }, "2020-01-01T00:00:00")
            conn.commit()
        finally:
            conn.close()

        # Sales page: Card vs Cash breakdown + transaction header shows "1 unit" (not 2) + Market day filter
        sales_html = c.get("/sales?period=today").text
        self.assertIn("PAYMENT BREAKDOWN", sales_html)
        self.assertIn("1 unit", sales_html)
        self.assertIn("Card charge", sales_html)
        self.assertIn("Market day", sales_html)
        from inventory.app import local_tz
        today_str = datetime.now(local_tz()).strftime("%Y-%m-%d")
        self.assertEqual(c.get(f"/sales?period=day&date={today_str}").status_code, 200)

        # Cash filter includes Zettle cash transactions (and excludes card); Card filter shows only card
        cash_only_html = c.get("/sales?period=today&source=cash").text
        self.assertIn("$15.00", cash_only_html)
        self.assertNotIn("Card charge", cash_only_html)
        card_only_html = c.get("/sales?period=today&source=card").text
        self.assertIn("$15.75", card_only_html)
        self.assertIn("Card charge", card_only_html)

        # Quick sale usability: sticky cart bar, hide out of stock, fast cash buttons
        qs_html = c.get("/quick-sale").text
        self.assertIn("sticky-cart", qs_html)
        self.assertIn("Hide out of stock", qs_html)
        self.assertIn("Exact", qs_html)

        # Insights page: Top products, Card fees collected, Early sell-out flags (Whiskey Honey <= 0 left)
        set_stock_count(1, honey_id, 0)
        ins_html = c.get("/insights?period=today").text
        self.assertIn("Card fees collected", ins_html)
        self.assertIn("$0.75", ins_html)
        self.assertIn("Early sell-out flags", ins_html)
        self.assertIn("Whiskey Honey", ins_html)

        # Settings polish: redirect_uri uses APP_BASE_URL / ironcladsystems.dev fallback + Non-Inventory section
        os.environ["APP_BASE_URL"] = "https://ledger.ironcladsystems.dev"
        try:
            set_html = c.get("/settings").text
            self.assertIn("https://ledger.ironcladsystems.dev/zettle/callback", set_html)
            self.assertIn("Non-Inventory &amp; Fee Items", set_html)
        finally:
            os.environ.pop("APP_BASE_URL", None)

    def test_marketplaces_and_market_days(self):
        from datetime import datetime
        from inventory.db import get_connection
        from inventory.markets import list_marketplaces

        c = self.client("zach")
        # 1. Create two marketplaces in Settings
        r1 = c.post("/settings/marketplaces", data={
            "name": "Sussex Farmers Market",
            "location": "Augusta, NJ",
            "booth_fee": "45.00",
            "travel_cost": "20.00",
        }, follow_redirects=False)
        self.assertEqual(r1.status_code, 303)
        c.post("/settings/marketplaces", data={
            "name": "Montclair Market",
            "location": "Montclair, NJ",
            "booth_fee": "60.00",
            "travel_cost": "15.00",
        }, follow_redirects=False)

        mps = list_marketplaces(1)
        self.assertEqual(len(mps), 2)
        sussex = next(m for m in mps if m["name"] == "Sussex Farmers Market")
        montclair = next(m for m in mps if m["name"] == "Montclair Market")

        # 2. Record a cash sale today -> should appear as an untagged sale day on Insights
        conn = get_connection()
        try:
            sku_id = conn.execute("SELECT id FROM skus WHERE merchant_id = 1 LIMIT 1").fetchone()["id"]
        finally:
            conn.close()
        c.post("/api/cash-sale", json={
            "client_uuid": "mp-sale-1",
            "items": [{"sku_id": sku_id, "quantity": 5}],
        })
        from inventory.app import local_tz
        today_str = datetime.now(local_tz()).strftime("%Y-%m-%d")
        ins_before = c.get("/insights?period=all").text
        self.assertIn("Untagged sale days", ins_before)
        self.assertIn(today_str, ins_before)

        # 3. Tag today as Sussex Farmers Market
        r_tag = c.post("/market-days/save", data={
            "market_date": today_str,
            "marketplace_id": str(sussex["id"]),
            "booth_fee": "45.00",
            "travel_cost": "20.00",
            "weather": "Sunny",
            "notes": "Great turnout",
            "next_url": "/insights?period=quarter",
        }, follow_redirects=False)
        self.assertEqual(r_tag.status_code, 303)

        ins_after = c.get("/insights?period=quarter").text
        self.assertIn("Sussex Farmers Market", ins_after)
        self.assertIn("$65.00", ins_after)
        self.assertIn("Sunny", ins_after)
        self.assertIn("Great turnout", ins_after)
        self.assertIn("Recommended cash drawer", ins_after)
        self.assertIn("$1 bills", ins_after)
        self.assertIn("30% morning-rush buffer", ins_after)
        self.assertIn("Suggested pack list", ins_after)
        self.assertIn("Copy pack list", ins_after)

        ins_montclair = c.get(f"/insights?period=quarter&marketplace={montclair['id']}").text
        self.assertIn("Starter float estimate", ins_montclair)

        # 4. Marketplace filter on Sales & Insights scopes to assigned days
        sales_sussex = c.get(f"/sales?period=today&marketplace={sussex['id']}").text
        self.assertNotIn("0 transactions", sales_sussex)
        self.assertIn("$30.00", sales_sussex)
        sales_montclair = c.get(f"/sales?period=today&marketplace={montclair['id']}").text
        self.assertIn("0 transactions", sales_montclair)

        # 5. Archive Montclair marketplace
        r_arch = c.post(f"/settings/marketplaces/{montclair['id']}/archive", follow_redirects=False)
        self.assertEqual(r_arch.status_code, 303)
        self.assertEqual(len(list_marketplaces(1)), 1)

    def test_three_way_payment_categories_venmo_paypal_and_retag(self):
        from datetime import datetime, timezone
        from inventory.db import get_connection
        from inventory.sync import import_purchase

        c = self.client("zach")
        conn = get_connection()
        try:
            sku_row = conn.execute("SELECT id, zettle_product_uuid, name FROM skus WHERE merchant_id = 1 LIMIT 1").fetchone()
            sku_id, prod_uuid, prod_name = sku_row["id"], sku_row["zettle_product_uuid"], sku_row["name"]
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            # 1. Zettle PayPal QR sale ($12.00) + Zettle Cash sale ($18.00)
            import_purchase(conn, 1, {
                "purchaseUUID": "p-paypal-1",
                "timestamp": now_iso + "+00:00",
                "amount": 1200,
                "payments": [{"type": "PAYPAL_QRC"}],
                "products": [{"productUuid": prod_uuid, "variantUuid": "", "name": prod_name, "quantity": "1", "unitPrice": 1200}],
            }, "2020-01-01T00:00:00")
            import_purchase(conn, 1, {
                "purchaseUUID": "p-zcash-retag",
                "timestamp": now_iso + "+00:00",
                "amount": 1800,
                "payments": [{"type": "IZETTLE_CASH"}],
                "products": [{"productUuid": prod_uuid, "variantUuid": "", "name": prod_name, "quantity": "1", "unitPrice": 1800}],
            }, "2020-01-01T00:00:00")
            conn.commit()
            zcash_sale_id = conn.execute(
                "SELECT id FROM sales WHERE external_id = 'p-zcash-retag'"
            ).fetchone()["id"]
        finally:
            conn.close()

        # 2. Quick sale Venmo transaction
        r_v = c.post("/api/cash-sale", json={
            "client_uuid": "qs-venmo-1",
            "payment_type": "venmo",
            "items": [{"sku_id": sku_id, "quantity": 1}],
        })
        self.assertEqual(r_v.status_code, 200)

        # 3. Re-tag the Zettle Cash sale ($18.00) to Venmo via Sales page
        r_retag = c.post(
            f"/sales/{zcash_sale_id}/payment-type",
            data={"payment_type": "venmo", "next_url": "/sales?period=today"},
            follow_redirects=False,
        )
        self.assertEqual(r_retag.status_code, 303)

        # Verify Sales breakdown shows Digital cash, Venmo, PayPal, and filters work
        sales_html = c.get("/sales?period=today").text
        self.assertIn("Digital cash", sales_html)
        self.assertIn("Physical cash", sales_html)
        self.assertIn("PayPal ($12.00)", sales_html)

        dig_list = c.get("/sales?period=today&source=digital").text.split('id="sales-list"', 1)[1]
        self.assertIn("$12.00", dig_list)
        self.assertIn("$18.00", dig_list)
        self.assertIn("$6.00", dig_list)

        pp_list = c.get("/sales?period=today&source=paypal").text.split('id="sales-list"', 1)[1]
        self.assertIn("$12.00", pp_list)
        self.assertNotIn("$18.00", pp_list)

        venmo_list = c.get("/sales?period=today&source=venmo").text.split('id="sales-list"', 1)[1]
        self.assertIn("$18.00", venmo_list)
        self.assertIn("$6.00", venmo_list)
        self.assertNotIn("$12.00", venmo_list)
        self.assertNotIn("pay-badge paypal", venmo_list)

        # Physical cash filter excludes both PayPal ($12) and re-tagged Venmo ($18)
        phys_list = c.get("/sales?period=today&source=cash").text.split('id="sales-list"', 1)[1]
        self.assertNotIn("$12.00", phys_list)
        self.assertNotIn("$18.00", phys_list)

    def test_payment_handles_settings_and_quick_sale_qr(self):
        c = self.client("zach")
        r = c.post(
            "/settings/payment-handles",
            data={
                "venmo_handle": "https://venmo.com/u/@CassberryFarm/",
                "paypal_handle": "https://www.paypal.me/CassberryFarm/",
            },
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

        settings_html = c.get("/settings").text
        self.assertIn("venmo.com/CassberryFarm", settings_html)
        self.assertIn("paypal.me/CassberryFarm", settings_html)

        qs_html = c.get("/quick-sale").text
        self.assertIn('"venmo_handle": "CassberryFarm"', qs_html)
        self.assertIn('"paypal_handle": "CassberryFarm"', qs_html)
        self.assertIn("qrcode.min.js", qs_html)
        self.assertIn("pay_qr.js", qs_html)
        self.assertIn('id="qrm"', qs_html)
        self.assertIn('id="digital-pay-box"', qs_html)

        self.assertEqual(c.get("/shared-static/qrcode.min.js").status_code, 200)
        self.assertEqual(c.get("/shared-static/pay_qr.js").status_code, 200)

    def test_lb_stock_unit_pack_list_and_units_count_birds_not_pounds(self):
        from datetime import datetime, timedelta, timezone
        from inventory.db import get_connection
        from inventory.markets import suggest_pack_list
        from inventory.sales import market_insights, record_cash_sale, sales_summary

        conn = get_connection()
        try:
            cur = conn.execute(
                """
                INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,
                                  name, variant_name, sku_code, category, price_cents,
                                  currency, active, sell_mode, updated_at)
                VALUES (1, 'p-turkey', '', 'Whole Turkey', '', '', 'Poultry', 750,
                        'USD', 1, 'lb_stock_unit', '2026-01-01T00:00:00')
                """
            )
            turkey_id = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO stock_ledger (merchant_id, sku_id, delta, reason, created_at) "
                "VALUES (1, ?, 10, 'initial', '2026-01-01T00:00:00')",
                (turkey_id,),
            )
            conn.commit()
        finally:
            conn.close()

        # Sell 2 whole turkeys weighing 16 lb each on the same day
        now_dt = datetime.now(timezone.utc)
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S")
        record_cash_sale(
            1, "turkey-sale-1",
            [{"sku_id": turkey_id, "quantity": 16.0}, {"sku_id": turkey_id, "quantity": 16.0}],
            occurred_at=now_iso,
        )

        since = (now_dt - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
        until = (now_dt + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")

        pack = suggest_pack_list(1, since, until, timezone.utc)
        turkey_pack = next(i for i in pack["items"] if i["name"] == "Whole Turkey")
        # 2 birds across pack["days"] (NOT 32 lbs -> 20/40 units!)
        expected_avg = round(2.0 / pack["days"], 1)
        self.assertEqual(turkey_pack["avg_per_day"], expected_avg)
        self.assertLessEqual(turkey_pack["pack_qty"], 3)
        self.assertEqual(turkey_pack["unit"], "units")

        ins = market_insights(1, since, until)
        turkey_ins = next(p for p in ins["top_by_revenue"] if p["name"] == "Whole Turkey")
        self.assertEqual(turkey_ins["units"], 2)
        self.assertEqual(turkey_ins["revenue_cents"], 32 * 750)

    def test_void_quick_sale_restores_stock_and_excludes_from_totals(self):
        from inventory.db import get_connection
        from inventory.stock import list_stock

        c = self.client("zach")
        sku = list_stock(1)[0]
        sku_id = sku["id"]
        start_on_hand = sku["on_hand"]

        # Record two Quick sales today: sale A (2 units) and sale B (3 units)
        r_a = c.post("/api/cash-sale", json={
            "client_uuid": "void-test-a",
            "payment_type": "cash",
            "items": [{"sku_id": sku_id, "quantity": 2}],
        })
        self.assertEqual(r_a.status_code, 200)
        sale_a_id = r_a.json()["sale_id"]

        r_b = c.post("/api/cash-sale", json={
            "client_uuid": "void-test-b",
            "payment_type": "venmo",
            "items": [{"sku_id": sku_id, "quantity": 3}],
        })
        self.assertEqual(r_b.status_code, 200)
        sale_b_id = r_b.json()["sale_id"]

        after_sales_on_hand = next(s["on_hand"] for s in list_stock(1) if s["id"] == sku_id)
        self.assertEqual(after_sales_on_hand, start_on_hand - 5)

        # 1. Void sale A WITH restore_stock=1 -> restores +2 stock and removes from default /sales list
        rv_a = c.post(
            f"/sales/{sale_a_id}/void",
            data={"restore_stock": "1", "next_url": "/sales?period=today"},
            follow_redirects=False,
        )
        self.assertEqual(rv_a.status_code, 303)
        after_void_a = next(s["on_hand"] for s in list_stock(1) if s["id"] == sku_id)
        self.assertEqual(after_void_a, start_on_hand - 3)

        default_list = c.get("/sales?period=today").text.split('id="sales-list"', 1)[1]
        self.assertNotIn(f"#{sale_a_id} ", default_list)
        self.assertIn(f"#{sale_b_id} ", default_list)

        # Visible under source=voided
        voided_list = c.get("/sales?period=today&source=voided").text.split('id="sales-list"', 1)[1]
        self.assertIn(f"#{sale_a_id} ", voided_list)

        # 2. Void sale B WITHOUT restore_stock -> stock remains unchanged (for old dev test sales)
        rv_b = c.post(
            f"/sales/{sale_b_id}/void",
            data={"restore_stock": "", "next_url": "/sales?period=today"},
            follow_redirects=False,
        )
        self.assertEqual(rv_b.status_code, 303)
        after_void_b = next(s["on_hand"] for s in list_stock(1) if s["id"] == sku_id)
        self.assertEqual(after_void_b, start_on_hand - 3)

        # 3. Attempting to void a Zettle sale is rejected
        conn = get_connection()
        try:
            z_row = conn.execute("SELECT id FROM sales WHERE merchant_id = 1 AND source = 'zettle' LIMIT 1").fetchone()
            z_id = int(z_row["id"])
        finally:
            conn.close()
        rv_z = c.post(f"/sales/{z_id}/void", data={"restore_stock": "1", "next_url": "/sales"}, follow_redirects=False)
        self.assertEqual(rv_z.status_code, 303)
        self.assertIn("Only+Quick+sale+transactions", rv_z.headers["location"])

    def test_market_day_mode_pack_live_quicksale_closeout_reopen_and_pack_ahead(self):
        import json
        from datetime import datetime, timedelta
        from inventory.app import local_tz
        from inventory.markets import close_market_day, compute_market_day_status, suggest_pack_list
        from inventory.stock import list_stock, set_stock_count

        c = self.client("zach")
        staff = self.client("marty")

        # Staff can open /market-day, while /inventory and /insights remain forbidden
        self.assertEqual(staff.get("/market-day").status_code, 200)
        self.assertEqual(staff.get("/inventory").status_code, 303)
        self.assertEqual(staff.get("/insights").status_code, 303)

        skus = [s for s in list_stock(1) if s.get("item_type", "product") != "fee" and s.get("show_in_quick_sale", 1)]
        s1, s2, s3 = skus[0], skus[1], skus[2]
        set_stock_count(1, s1["id"], 40, created_by=1)
        set_stock_count(1, s2["id"], 30, created_by=1)
        set_stock_count(1, s3["id"], 25, created_by=1)

        tz = local_tz()
        today_d = datetime.now(tz).date()
        today_iso = today_d.isoformat()
        tomorrow_iso = (today_d + timedelta(days=1)).isoformat()

        # 1. Pack-Ahead for tomorrow: virtual allocation does NOT touch stock_ledger or today's Quick Sale
        r_plan = c.post(
            "/market-day/pack",
            data={
                "market_date": tomorrow_iso,
                "new_marketplace_name": "Sunday Harbor Market",
                "booth_fee": "35.00",
                "travel_cost": "10.00",
                "starting_cash": "80.00",
                f"brought_{s1['id']}": "12",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_plan.status_code, 303)
        plan_html = c.get(f"/market-day?date={tomorrow_iso}").text
        self.assertIn("Pack ahead", plan_html)
        self.assertIn("Sunday Harbor Market", plan_html)
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == s1["id"]), 40)
        self.assertNotIn('id="qs-booth-bar"', c.get("/quick-sale").text)

        # 2. Start today's Market Day (including any early-bird seeded sales already on today_iso)
        pre_md = compute_market_day_status(1, today_iso, tz)
        pre_s1 = next(it["sold_qty"] for it in pre_md["skus"] if it["sku_id"] == s1["id"])
        pre_s2 = next(it["sold_qty"] for it in pre_md["skus"] if it["sku_id"] == s2["id"])
        pre_cash_cents = pre_md["physical_cash_cents"]

        r_pack = staff.post(
            "/market-day/pack",
            data={
                "market_date": today_iso,
                "new_marketplace_name": "Downtown Saturday Market",
                "booth_fee": "20.00",
                "travel_cost": "5.00",
                "starting_cash": "100.00",
                f"brought_{s1['id']}": str(6 + pre_s1),
                f"brought_{s2['id']}": str(4 + pre_s2),
                f"brought_{s3['id']}": "0",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_pack.status_code, 303)
        # Virtual allocation keeps main warehouse stock untouched
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == s1["id"]), 40)

        # Quick Sale reflects active booth bar, At booth (2) scope chip, and per-SKU booth counts
        qs_html = staff.get("/quick-sale").text
        self.assertIn('id="qs-booth-bar"', qs_html)
        self.assertIn("Downtown Saturday Market", qs_html)
        self.assertIn("At booth (2)", qs_html)
        qs_skus_raw = qs_html.split('<script id="skus" type="application/json">', 1)[1].split("</script>", 1)[0]
        qs_skus = {x["id"]: x for x in json.loads(qs_skus_raw)}
        self.assertTrue(qs_skus[s1["id"]]["booth_packed"])
        self.assertEqual(qs_skus[s1["id"]]["booth_left"], 6)
        self.assertFalse(qs_skus[s3["id"]]["booth_packed"])

        # 3. Ring up sales: sell all remaining 6 of s1 (cash) + 1 of s2 (venmo)
        r_sale1 = staff.post("/api/cash-sale", json={
            "client_uuid": "mday-cash-1",
            "payment_type": "cash",
            "items": [{"sku_id": s1["id"], "quantity": 6}],
        })
        self.assertEqual(r_sale1.status_code, 200)
        cash_sale_cents = r_sale1.json()["total_cents"]

        r_sale2 = staff.post("/api/cash-sale", json={
            "client_uuid": "mday-venmo-1",
            "payment_type": "venmo",
            "items": [{"sku_id": s2["id"], "quantity": 1}],
        })
        self.assertEqual(r_sale2.status_code, 200)

        # Mid-market +1 restock on s2 -> 4 left at booth
        r_restock = staff.post(
            "/market-day/restock",
            data={"market_date": today_iso, "sku_id": str(s2["id"]), "delta_qty": "1"},
            follow_redirects=False,
        )
        self.assertEqual(r_restock.status_code, 303)

        live_md = compute_market_day_status(1, today_iso, tz)
        by_sid = {it["sku_id"]: it for it in live_md["packed_items"]}
        self.assertTrue(by_sid[s1["id"]]["booth_sold_out"])
        self.assertEqual(by_sid[s1["id"]]["left_at_booth"], 0)
        # Main stock still has 34 at home, yet booth sold out is flagged!
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == s1["id"]), 34)
        self.assertEqual(by_sid[s2["id"]]["brought_qty"], 5 + pre_s2)
        self.assertEqual(by_sid[s2["id"]]["left_at_booth"], 4)

        expected_drawer = 10000 + pre_cash_cents + cash_sale_cents
        self.assertEqual(live_md["expected_drawer_cents"], expected_drawer)

        # 4. Close out Market Day with 1 write-off on s2 and exact cash drawer count
        s2_before_close = next(s["on_hand"] for s in list_stock(1) if s["id"] == s2["id"])
        r_close = staff.post(
            "/market-day/close",
            data={
                "market_date": today_iso,
                "counted_cash": f"{expected_drawer / 100:.2f}",
                "weather": "Sunny",
                "notes": "Great crowd",
                f"writeoff_{s2['id']}": "1",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_close.status_code, 303)

        # Write-off deducted 1 from s2 stock_ledger; Quick Sale booth bar turns off once closed
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == s2["id"]), s2_before_close - 1)
        self.assertNotIn('id="qs-booth-bar"', staff.get("/quick-sale").text)
        closed_html = c.get(f"/market-day?date={today_iso}").text
        self.assertIn("MARKET SCORECARD", closed_html)
        self.assertIn("Exact ($0.00)", closed_html)

        # True booth sellout on s1 triggers 1.5x buffer in Suggested Pack List despite 34 units left at home!
        win_s, win_e = live_md["window_start_utc"], (datetime.utcnow() + timedelta(days=1)).isoformat(timespec="seconds")
        pack_sug = suggest_pack_list(1, "2020-01-01T00:00:00", win_e, tz)
        s1_sug = next(it for it in pack_sug["items"] if it["sku_id"] == s1["id"])
        self.assertTrue(s1_sug["booth_sold_out"])
        self.assertTrue(s1_sug["sold_out"])

        # 5. Deterministic window cutoff check: evening post-closeout sale stays separate from closed scorecard
        past_date = "2026-10-10"
        c.post("/market-day/pack", data={
            "market_date": past_date,
            "new_marketplace_name": "Autumn Pop-Up",
            "booth_fee": "15.00",
            f"brought_{s1['id']}": "5",
        })
        c.post("/api/cash-sale", json={
            "client_uuid": "mday-morning-oct10",
            "occurred_at": "2026-10-10T14:00:00",
            "payment_type": "cash",
            "items": [{"sku_id": s1["id"], "quantity": 2}],
        })
        close_market_day(1, past_date, tz, closed_at_override="2026-10-10T18:00:00", created_by=1)
        c.post("/api/cash-sale", json={
            "client_uuid": "mday-evening-oct10",
            "occurred_at": "2026-10-10T21:00:00",
            "payment_type": "cash",
            "items": [{"sku_id": s1["id"], "quantity": 1}],
        })
        oct_md = compute_market_day_status(1, past_date, tz)
        self.assertEqual(oct_md["txns_count"], 1)
        oct_s1 = next(it for it in oct_md["packed_items"] if it["sku_id"] == s1["id"])
        self.assertEqual(oct_s1["sold_qty"], 2)

        # 6. Reopen today's Market Day -> reverses closeout stock adjustment cleanly
        r_reopen = c.post("/market-day/reopen", data={"market_date": today_iso}, follow_redirects=False)
        self.assertEqual(r_reopen.status_code, 303)
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == s2["id"]), s2_before_close)
        self.assertIn('id="qs-booth-bar"', c.get("/quick-sale").text)

    def test_admin_and_settings_crud_cleanup(self):
        from datetime import datetime, timedelta
        from inventory import sync
        from inventory.merchants import list_members
        from shared.auth import get_user_by_username

        admin = self.client("zach")
        # 1. Seed a Zettle sync timestamp and check human-readable formatting + apostrophe safety on /admin
        sync.save_connection(1, {"access_token": "tok_a", "refresh_token": "tok_r", "expires_in": 3600})
        sync_iso = (datetime.utcnow() - timedelta(minutes=5)).isoformat(timespec="seconds")
        conn = get_connection()
        conn.execute(
            "INSERT OR REPLACE INTO sync_state (merchant_id, key, value) VALUES (1, 'last_sync_at', ?)",
            (sync_iso,),
        )
        conn.commit()
        conn.close()

        admin.post(
            "/admin/merchants/create",
            data={"merchant_name": "Zach's Bees", "owner_username": ""},
        )
        admin_html = admin.get("/admin").text
        self.assertIn("5 min ago", admin_html)
        self.assertNotIn(sync_iso, admin_html)
        self.assertIn("Zach&#39;s Bees", admin_html)
        self.assertIn('data-name="Zach&#39;s Bees"', admin_html)

        # 2. Create user from /admin/users/create with initial workspace + role
        r_cu = admin.post(
            "/admin/users/create",
            data={
                "username": "ssmith",
                "display_name": "SAAAAAAAM",
                "password": "initial99",
                "merchant_id": "1",
                "role": "manager",
            },
        )
        self.assertEqual(r_cu.status_code, 303)
        self.assertIn("tab=users", r_cu.headers["location"])
        ssmith = get_user_by_username("ssmith")
        self.assertIsNotNone(ssmith)
        self.assertEqual(
            next(m["role"] for m in list_members(1) if m["user_id"] == ssmith["id"]),
            "manager",
        )

        # 3. Inline role update via /admin/members/role and assign existing user via existing_user_id
        r_role = admin.post(
            "/admin/members/role",
            data={"merchant_id": "1", "user_id": str(ssmith["id"]), "role": "staff"},
        )
        self.assertEqual(r_role.status_code, 303)
        self.assertEqual(
            next(m["role"] for m in list_members(1) if m["user_id"] == ssmith["id"]),
            "staff",
        )

        admin.post(
            "/admin/users/create",
            data={"username": "alex", "display_name": "Alex", "password": "alexpass"},
        )
        alex = get_user_by_username("alex")
        self.assertNotIn(alex["id"], {m["user_id"] for m in list_members(1)})
        r_ex = admin.post(
            "/admin/members/save",
            data={"merchant_id": "1", "existing_user_id": str(alex["id"]), "role": "manager"},
        )
        self.assertEqual(r_ex.status_code, 303)
        self.assertEqual(
            next(m["role"] for m in list_members(1) if m["user_id"] == alex["id"]),
            "manager",
        )

        # 4. Update user display name, password, and Super Admin flag via /admin/users/update
        r_up = admin.post(
            "/admin/users/update",
            data={
                "user_id": str(ssmith["id"]),
                "display_name": "Sam Smith",
                "new_password": "newpass99",
                "is_admin": "1",
            },
        )
        self.assertEqual(r_up.status_code, 303)
        ssmith_after = get_user_by_username("ssmith")
        self.assertEqual(ssmith_after["display_name"], "Sam Smith")
        self.assertTrue(ssmith_after["is_admin"])
        sam_client = TestClient(self.app, follow_redirects=False)
        self.assertEqual(
            sam_client.post("/login", data={"username": "ssmith", "password": "newpass99"}).status_code,
            303,
        )

        # 5. Guardrails on /admin/users/delete and last Super Admin
        zach = get_user_by_username("zach")
        self.assertIn(
            "You+cannot+delete+your+own+account",
            admin.post("/admin/users/delete", data={"user_id": str(zach["id"])}).headers["location"],
        )
        self.assertIsNotNone(get_user_by_username("zach"))

        # Demote ssmith then verify zach (last Super Admin) cannot revoke his own admin flag
        admin.post(
            "/admin/users/update",
            data={"user_id": str(ssmith["id"]), "display_name": "Sam Smith", "new_password": ""},
        )
        self.assertIn(
            "last+Super+Admin",
            admin.post(
                "/admin/users/update",
                data={"user_id": str(zach["id"]), "display_name": zach["display_name"], "new_password": ""},
            ).headers["location"],
        )

        # Delete ssmith cleanly
        r_del = admin.post("/admin/users/delete", data={"user_id": str(ssmith["id"])})
        self.assertEqual(r_del.status_code, 303)
        self.assertIsNone(get_user_by_username("ssmith"))

        # 6. Iron Ledger /settings workspace rename + inline role change + last-owner guard
        r_ren = admin.post("/settings/merchant/rename", data={"name": "Cassberry Apiary"})
        self.assertEqual(r_ren.status_code, 303)
        self.assertIn("Cassberry Apiary", admin.get("/settings").text)

        r_sr = admin.post(
            "/settings/members/role",
            data={"user_id": str(alex["id"]), "role": "staff"},
        )
        self.assertEqual(r_sr.status_code, 303)
        self.assertEqual(
            next(m["role"] for m in list_members(1) if m["user_id"] == alex["id"]),
            "staff",
        )
        r_last = admin.post(
            "/settings/members/role",
            data={"user_id": str(zach["id"]), "role": "manager"},
        )
        self.assertIn("Cannot+demote+the+last+owner", r_last.headers["location"])
        self.assertEqual(
            next(m["role"] for m in list_members(1) if m["user_id"] == zach["id"]),
            "owner",
        )

    def test_market_day_edit_delete_closeout_reversal_and_staff_block(self):
        from datetime import datetime, timedelta
        from inventory.market_day import compute_market_day_status, list_all_market_days
        from inventory.marketplaces import save_marketplace
        from inventory.stock import list_stock
        from inventory.web import local_tz

        owner = self.client("zach")
        staff_user = owner.post(
            "/settings/members",
            data={"username": "booth_helper", "role": "staff", "display_name": "Booth Helper", "password": "honey1234"},
        )
        self.assertEqual(staff_user.status_code, 303)
        staff = self.client("booth_helper")

        mp1_id = save_marketplace(1, name="Test Stand", location="Oak St", booth_fee_cents=3500, travel_cost_cents=1500)
        mp2_id = save_marketplace(1, name="Moved Stand", location="Elm Ave", booth_fee_cents=2500, travel_cost_cents=500)

        skus = [s for s in list_stock(1) if s["sell_mode"] == "unit" and s["item_type"] == "product"]
        sku = skus[0]
        pre_on_hand = sku["on_hand"]

        today_d = datetime.now(local_tz()).date()
        d1 = (today_d - timedelta(days=2)).isoformat()
        d2 = (today_d - timedelta(days=1)).isoformat()

        r_pack1 = owner.post(
            "/market-day/pack",
            data={
                "market_date": d1,
                "marketplace_id": str(mp1_id),
                "booth_fee": "35.00",
                "travel_cost": "15.00",
                "starting_cash": "100.00",
                f"brought_{sku['id']}": "5",
            },
        )
        self.assertEqual(r_pack1.status_code, 303)
        r_pack2 = owner.post(
            "/market-day/pack",
            data={
                "market_date": d2,
                "marketplace_id": str(mp2_id),
                "booth_fee": "25.00",
                f"brought_{sku['id']}": "2",
            },
        )
        self.assertEqual(r_pack2.status_code, 303)

        page_html = owner.get(f"/market-day?date={d1}").text
        self.assertIn("All Market Days", page_html)
        self.assertIn("Edit details", page_html)
        self.assertIn("Delete market day", page_html)

        # Staff cannot update details or delete Market Days
        r_staff_edit = staff.post(
            "/market-day/details",
            data={"market_date": d1, "marketplace_id": str(mp2_id)},
        )
        self.assertEqual(r_staff_edit.status_code, 303)
        self.assertEqual(r_staff_edit.headers["location"], "/quick-sale")
        r_staff_del = staff.post("/market-day/delete", data={"market_date": d1})
        self.assertEqual(r_staff_del.status_code, 303)
        self.assertEqual(r_staff_del.headers["location"], "/quick-sale")

        # Date collision check returns Error flash cleanly
        r_conflict = owner.post(
            "/market-day/details",
            data={"market_date": d1, "new_market_date": d2, "marketplace_id": str(mp1_id)},
        )
        self.assertIn("Another+Market+Day+already+exists", r_conflict.headers["location"])

        # Edit details + move date to non-conflicting date d3
        d3 = (today_d - timedelta(days=3)).isoformat()
        r_upd = owner.post(
            "/market-day/details",
            data={
                "market_date": d1,
                "new_market_date": d3,
                "marketplace_id": str(mp2_id),
                "booth_fee": "42.50",
                "travel_cost": "12.25",
                "starting_cash": "75.00",
                "weather": "Sunny",
                "notes": "Updated test market notes",
            },
        )
        self.assertIn(f"date={d3}", r_upd.headers["location"])
        md3 = compute_market_day_status(1, d3, local_tz())
        self.assertEqual(md3["market_day"]["marketplace_id"], mp2_id)
        self.assertEqual(md3["booth_fee_cents"], 4250)
        self.assertEqual(md3["travel_cost_cents"], 1225)
        self.assertEqual(md3["starting_cash_cents"], 7500)
        self.assertEqual(md3["market_day"]["weather"], "Sunny")
        self.assertEqual(md3["market_day"]["notes"], "Updated test market notes")

        # Close out d3 with a write-off (-2 units), verify on_hand dropped by 2, then delete d3 and verify reversal
        r_close = owner.post(
            "/market-day/close",
            data={"market_date": d3, f"writeoff_{sku['id']}": "2"},
        )
        self.assertEqual(r_close.status_code, 303)
        after_close = next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"])
        self.assertEqual(after_close, pre_on_hand - 2)

        r_del3 = owner.post("/market-day/delete", data={"market_date": d3})
        self.assertIn("reversed+1+closeout+stock+adjustment", r_del3.headers["location"])
        after_del3 = next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"])
        self.assertEqual(after_del3, pre_on_hand)
        self.assertNotIn(d3, [x["market_date"] for x in list_all_market_days(1, today_d.isoformat())])

        # /market-days/delete (Insights route) also safely reverses closeout adjustments
        r_close2 = owner.post("/market-day/close", data={"market_date": d2, f"writeoff_{sku['id']}": "1"})
        self.assertEqual(r_close2.status_code, 303)
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), pre_on_hand - 1)
        r_del2 = owner.post("/market-days/delete", data={"market_date": d2, "next_url": "/insights"})
        self.assertEqual(r_del2.status_code, 303)
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), pre_on_hand)
        self.assertNotIn(d2, [x["market_date"] for x in list_all_market_days(1, today_d.isoformat())])

    def test_marketplace_edit_and_delete_guard(self):
        from datetime import datetime
        from inventory.marketplaces import list_marketplaces, save_market_day
        from inventory.web import local_tz

        owner = self.client("zach")
        owner.post(
            "/settings/marketplaces",
            data={"name": "Unused Venue", "location": "North Lot", "booth_fee": "10.00", "travel_cost": "5.00"},
        )
        owner.post(
            "/settings/marketplaces",
            data={"name": "Busy Venue", "location": "Fairgrounds", "booth_fee": "50.00", "travel_cost": "20.00"},
        )
        mps = {m["name"]: m for m in list_marketplaces(1, include_inactive=True)}
        unused_id = mps["Unused Venue"]["id"]
        busy_id = mps["Busy Venue"]["id"]

        # Edit Unused Venue in place
        r_edit = owner.post(
            "/settings/marketplaces",
            data={
                "marketplace_id": str(unused_id),
                "name": "Unused Venue Edited",
                "location": "South Lot",
                "booth_fee": "15.50",
                "travel_cost": "7.25",
            },
        )
        self.assertEqual(r_edit.status_code, 303)
        mps_after = {m["id"]: m for m in list_marketplaces(1, include_inactive=True)}
        self.assertEqual(mps_after[unused_id]["name"], "Unused Venue Edited")
        self.assertEqual(mps_after[unused_id]["booth_fee_cents"], 1550)

        # Link a Market Day to Busy Venue -> hard delete must refuse
        save_market_day(1, datetime.now(local_tz()).date().isoformat(), busy_id)
        r_blk = owner.post(f"/settings/marketplaces/{busy_id}/delete")
        self.assertIn("Error%3A+Cannot+delete", r_blk.headers["location"])
        self.assertIn(busy_id, {m["id"] for m in list_marketplaces(1, include_inactive=True)})

        # Delete Unused Venue Edited -> allowed and removed
        r_del = owner.post(f"/settings/marketplaces/{unused_id}/delete")
        self.assertIn("Deleted+marketplace", r_del.headers["location"])
        self.assertNotIn(unused_id, {m["id"] for m in list_marketplaces(1, include_inactive=True)})

    def test_quick_sale_edit_delete_void_then_delete_and_stock_integrity(self):
        from datetime import datetime
        from inventory.stock import list_stock
        from inventory.web import local_tz

        owner = self.client("zach")
        sku = next(s for s in list_stock(1) if s["sell_mode"] == "unit" and s["item_type"] == "product")
        start_hand = sku["on_hand"]

        # 1. Create a Quick sale of qty 2 -> stock drops by 2
        res = owner.post(
            "/api/cash-sale",
            json={
                "client_uuid": "tx-crud-edit-1",
                "payment_type": "cash",
                "items": [{"sku_id": sku["id"], "quantity": 2}],
            },
        )
        self.assertEqual(res.status_code, 200)
        conn = get_connection()
        try:
            sale1_id = conn.execute(
                "SELECT id FROM sales WHERE merchant_id = 1 AND external_id = 'tx-crud-edit-1'"
            ).fetchone()["id"]
            si1_id = conn.execute(
                "SELECT id FROM sale_items WHERE sale_id = ?", (sale1_id,)
            ).fetchone()["id"]
        finally:
            conn.close()
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand - 2)

        # Verify /sales page renders cleanly with Edit & Delete controls
        sales_html = owner.get("/sales?period=today").text
        self.assertIn(f'data-sale-id="{sale1_id}"', sales_html)
        self.assertIn("Voided / Excluded", sales_html)

        # 2. Edit Quick sale -> qty 2 -> 4, price $9.50, payment_type venmo, timestamp
        dt_local = datetime.now(local_tz()).replace(hour=10, minute=15, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")
        r_edit = owner.post(
            f"/sales/{sale1_id}/edit",
            data={
                "next_url": "/sales?period=today&msg=Stale",
                "occurred_at_local": dt_local,
                "payment_type": "venmo",
                f"qty_{si1_id}": "4",
                f"price_{si1_id}": "9.50",
            },
        )
        self.assertEqual(r_edit.status_code, 303)
        self.assertNotIn("Stale", r_edit.headers["location"])
        self.assertIn("Updated+Quick+sale", r_edit.headers["location"])
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand - 4)
        conn = get_connection()
        try:
            s1_row = conn.execute("SELECT total_cents, payment_type FROM sales WHERE id = ?", (sale1_id,)).fetchone()
            self.assertEqual(s1_row["total_cents"], 3800)
            self.assertEqual(s1_row["payment_type"], "venmo")
        finally:
            conn.close()

        # 3. Void sale1 (restore stock) -> stock returns to start_hand; then permanently delete it -> NO double-restore!
        owner.post(f"/sales/{sale1_id}/void", data={"restore_stock": "1", "next_url": "/sales"})
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand)
        r_del1 = owner.post(f"/sales/{sale1_id}/delete", data={"restore_stock": "1", "next_url": "/sales"})
        self.assertEqual(r_del1.status_code, 303)
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand)
        conn = get_connection()
        try:
            self.assertIsNone(conn.execute("SELECT id FROM sales WHERE id = ?", (sale1_id,)).fetchone())
        finally:
            conn.close()

        # 4. Direct delete with restore_stock=1 restores once
        owner.post(
            "/api/cash-sale",
            json={"client_uuid": "tx-crud-del-restore", "items": [{"sku_id": sku["id"], "quantity": 3}]},
        )
        conn = get_connection()
        try:
            sale2_id = conn.execute(
                "SELECT id FROM sales WHERE merchant_id = 1 AND external_id = 'tx-crud-del-restore'"
            ).fetchone()["id"]
        finally:
            conn.close()
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand - 3)
        owner.post(f"/sales/{sale2_id}/delete", data={"restore_stock": "1", "next_url": "/sales"})
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand)

        # 5. Direct delete with restore_stock="" preserves stock deduction as adjustment
        owner.post(
            "/api/cash-sale",
            json={"client_uuid": "tx-crud-del-keep", "items": [{"sku_id": sku["id"], "quantity": 2}]},
        )
        conn = get_connection()
        try:
            sale3_id = conn.execute(
                "SELECT id FROM sales WHERE merchant_id = 1 AND external_id = 'tx-crud-del-keep'"
            ).fetchone()["id"]
        finally:
            conn.close()
        owner.post(f"/sales/{sale3_id}/delete", data={"restore_stock": "", "next_url": "/sales"})
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand - 2)
        conn = get_connection()
        try:
            self.assertIsNone(conn.execute("SELECT id FROM sales WHERE id = ?", (sale3_id,)).fetchone())
        finally:
            conn.close()

    def test_zettle_sale_exclude_blocks_reimport_and_restore(self):
        from datetime import datetime, timezone
        from inventory.sales import sales_summary
        from inventory.stock import list_stock
        from inventory.sync import import_purchase

        owner = self.client("zach")
        before_summ = sales_summary(1, "2000-01-01T00:00:00", "2099-01-01T00:00:00")
        conn = get_connection()
        try:
            sku = conn.execute(
                "SELECT id, zettle_product_uuid, zettle_variant_uuid, name"
                " FROM skus WHERE merchant_id = 1 AND zettle_product_uuid != ''"
                " AND sell_mode = 'unit' AND item_type = 'product' LIMIT 1"
            ).fetchone()
            sku_id = sku["id"]
            p_uuid = sku["zettle_product_uuid"]
            v_uuid = sku["zettle_variant_uuid"]
            p_name = sku["name"]
            start_hand = next(s["on_hand"] for s in list_stock(1) if s["id"] == sku_id)

            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            purchase = {
                "purchaseUUID": "z-test-exclude-1",
                "timestamp": now_iso + "+00:00",
                "amount": 2400,
                "payments": [{"type": "IZETTLE_CARD"}],
                "products": [
                    {"productUuid": p_uuid, "variantUuid": v_uuid, "name": p_name, "quantity": "2", "unitPrice": 1200}
                ],
            }
            import_purchase(conn, 1, purchase, "2020-01-01T00:00:00")
            conn.commit()
            z_id = conn.execute(
                "SELECT id FROM sales WHERE merchant_id = 1 AND source = 'zettle' AND external_id = 'z-test-exclude-1'"
            ).fetchone()["id"]
        finally:
            conn.close()

        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku_id), start_hand - 2)

        # /void still rejects Zettle sales
        r_void = owner.post(f"/sales/{z_id}/void", data={"restore_stock": "1", "next_url": "/sales"})
        self.assertIn("Only+Quick+sale+transactions", r_void.headers["location"])

        # /exclude voids Zettle sale, restores stock, excludes from summary, and prevents re-import
        r_exc = owner.post(f"/sales/{z_id}/exclude", data={"restore_stock": "1", "next_url": "/sales"})
        self.assertIn("Excluded+Zettle+sale", r_exc.headers["location"])
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku_id), start_hand)

        conn = get_connection()
        try:
            inserted_again = import_purchase(conn, 1, purchase, "2020-01-01T00:00:00")
            conn.commit()
            self.assertFalse(inserted_again)
            row = conn.execute("SELECT status FROM sales WHERE id = ?", (z_id,)).fetchone()
            self.assertEqual(row["status"], "voided")
        finally:
            conn.close()

        summ_exc = sales_summary(1, "2000-01-01T00:00:00", "2099-01-01T00:00:00")
        self.assertEqual(summ_exc["count"], before_summ["count"])

        # Restore Zettle sale -> status returns to completed and stock deduction is re-applied
        r_res = owner.post(f"/sales/{z_id}/restore", data={"rededuct_stock": "1", "next_url": "/sales"})
        self.assertIn("Restored+sale", r_res.headers["location"])
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku_id), start_hand - 2)
        summ_res = sales_summary(1, "2000-01-01T00:00:00", "2099-01-01T00:00:00")
        self.assertEqual(summ_res["count"], before_summ["count"] + 1)
        self.assertEqual(summ_res["total_cents"], before_summ["total_cents"] + 2400)

    def test_manual_stock_ledger_entry_delete_and_sale_guard(self):
        from inventory.stock import list_stock

        owner = self.client("zach")
        sku = next(s for s in list_stock(1) if s["sell_mode"] == "unit" and s["item_type"] == "product")
        start_hand = sku["on_hand"]

        # Create a manual adjustment (+7) and a Quick sale (-1)
        owner.post(
            "/inventory/stock",
            data={"sku_id": str(sku["id"]), "mode": "restock", "quantity": "7", "note": "Mistyped restock"},
        )
        owner.post(
            "/api/cash-sale",
            json={"client_uuid": "tx-ledger-guard", "items": [{"sku_id": sku["id"], "quantity": 1}]},
        )
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand + 6)

        hist = owner.get(f"/api/stock/{sku['id']}/history").json()["entries"]
        sale_entry = next(e for e in hist if e["reason"] == "sale")
        manual_entry = next(e for e in hist if e["note"] == "Mistyped restock")
        self.assertFalse(sale_entry["can_delete"])
        self.assertTrue(manual_entry["can_delete"])

        # Deleting sale-linked ledger entry must fail
        r_fail = owner.post(f"/inventory/stock/ledger/{sale_entry['id']}/delete")
        self.assertIn("Error%3A+Cannot+delete+a+sale+stock+deduction", r_fail.headers["location"])
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand + 6)

        # Deleting manual entry succeeds and restores on_hand
        r_ok = owner.post(f"/inventory/stock/ledger/{manual_entry['id']}/delete")
        self.assertIn("Removed+stock+ledger+entry", r_ok.headers["location"])
        self.assertEqual(next(s["on_hand"] for s in list_stock(1) if s["id"] == sku["id"]), start_hand - 1)

    def test_homestead_sales_appear_in_iron_ledger_with_payment_crud_and_zero_double_booking(self):
        import csv
        from datetime import datetime, timedelta
        import io
        from inventory.web import local_tz
        from homestead.db.batches import (
            add_batch_harvest,
            add_batch_sale,
            list_batch_harvests,
            save_batch,
        )
        from homestead.db.customers import (
            save_customer,
            settle_customer_batch_pickup,
            update_harvest_assignment,
        )
        from homestead.tax_books import build_unified_tax_books
        from inventory.marketplaces import save_marketplace, save_market_day
        from inventory.sales import sales_summary
        from inventory.stock import list_stock

        owner = self.client("zach")
        conn = get_connection()
        try:
            zach_id = conn.execute("SELECT id FROM users WHERE username = 'zach'").fetchone()["id"]
        finally:
            conn.close()

        # Seed Homestead livestock batch with:
        # 1) Pickup-settled Venmo sale ($68.50)
        # 2) Older untagged paid sale ($55.00, no payment_method)
        # 3) Manual bulk Customer Sale paid by Check ($42.00)
        # 4) Home Freezer allocation ($0, must NOT show in Iron Ledger or Tax income)
        bid = save_batch(
            {
                "name": "Thanksgiving 2026",
                "species": "turkey chicks",
                "quantity": 10,
                "start_date": "2026-07-01",
                "days_to_birth": 0,
                "weeks_to_proc": 18,
                "feed_total": 50.0,
                "sale_price_per_lb": 4.0,
            },
            user_id=zach_id,
        )
        d_today = datetime.now(local_tz()).date()
        d_sale = d_today.isoformat()
        d_venmo = (d_today - timedelta(days=1)).isoformat()
        d_untagged = (d_today - timedelta(days=2)).isoformat()
        c1 = save_customer(zach_id, "Sarah Venmo")
        c2 = save_customer(zach_id, "Tom Untagged")
        h_venmo = add_batch_harvest(bid, d_venmo, 1, 15.0, 0.0, for_sale=True)
        h_untagged = add_batch_harvest(bid, d_untagged, 1, 12.0, 0.0, for_sale=True)
        update_harvest_assignment(bid, h_venmo, customer_id=c1, for_sale=True, actual_sale_price=68.50)
        settle_customer_batch_pickup(
            zach_id, bid, c1, collected_today=68.50, mark_paid=True, mark_picked_up=True,
            bird_ids=[h_venmo], payment_method="venmo",
        )
        update_harvest_assignment(
            bid, h_untagged, customer_id=c2, for_sale=True, actual_sale_price=55.00,
            payment_status="paid", pickup_status="picked_up", payment_method="",
        )
        add_batch_sale(bid, d_sale, "Customer Sale", 10.0, 42.00, notes="Halves", payment_method="check")
        add_batch_sale(bid, d_sale, "Home Freezer", 14.0, 0.0, notes="Family freezer")

        # Also add one Iron Ledger Quick sale (POS)
        sku = next(s for s in list_stock(1) if s["sell_mode"] == "unit" and s["item_type"] == "product")
        owner.post(
            "/api/cash-sale",
            json={"client_uuid": "tx-bridge-pos-1", "items": [{"sku_id": sku["id"], "quantity": 1}]},
        )
        conn = get_connection()
        try:
            pos_id = conn.execute(
                "SELECT id FROM sales WHERE merchant_id = 1 AND external_id = 'tx-bridge-pos-1'"
            ).fetchone()["id"]
        finally:
            conn.close()

        # Verify /sales?period=all includes Homestead + POS, hides Home Freezer
        all_html = owner.get("/sales?period=all").text
        all_list = all_html.split('id="sales-list"', 1)[1]
        self.assertIn("Sarah Venmo", all_list)
        self.assertIn("Tom Untagged", all_list)
        self.assertIn("Halves", all_list)
        self.assertNotIn("Family freezer", all_list)
        self.assertIn("Needs payment tag", all_html)

        # Verify filters: source=homestead, source=unset, source=check, and marketplace filter exclusion
        hs_list = owner.get("/sales?period=all&source=homestead").text.split('id="sales-list"', 1)[1]
        self.assertIn("Sarah Venmo", hs_list)
        self.assertNotIn(f"#{pos_id}", hs_list)

        unset_list = owner.get("/sales?period=all&source=unset").text.split('id="sales-list"', 1)[1]
        self.assertIn("Tom Untagged", unset_list)
        self.assertNotIn("Sarah Venmo", unset_list)

        chk_list = owner.get("/sales?period=all&source=check").text.split('id="sales-list"', 1)[1]
        self.assertIn("Halves", chk_list)
        self.assertNotIn("Sarah Venmo", chk_list)

        mp_id = save_marketplace(1, name="Saturday Market")
        save_market_day(1, d_sale, mp_id)
        mp_list = owner.get(f"/sales?period=all&marketplace={mp_id}").text.split('id="sales-list"', 1)[1]
        self.assertNotIn("Sarah Venmo", mp_list)
        self.assertNotIn("Halves", mp_list)

        # Re-tag the older untagged Homestead sale right inside Iron Ledger -> persists in Homestead!
        r_tag = owner.post(
            "/sales/homestead/payment-type",
            data={
                "record_type": "harvest",
                "record_ids": str(h_untagged),
                "payment_type": "check",
                "next_url": "/sales?period=all&source=unset",
            },
        )
        self.assertEqual(r_tag.status_code, 303)
        self.assertIn("Tagged+Homestead+transaction+payment+as+Check", r_tag.headers["location"])
        hv_rows = {int(h["id"]): h for h in list_batch_harvests(bid)}
        self.assertEqual(hv_rows[h_untagged]["payment_method"], "check")

        unset_after = owner.get("/sales?period=all&source=unset").text
        self.assertNotIn("Tom Untagged", unset_after.split('id="sales-list"', 1)[1])

        # Tenant isolation: another workspace owner cannot modify merchant 1's Homestead records
        owner.post(
            "/admin/merchants/create",
            data={
                "merchant_name": "Second Farm",
                "owner_username": "otherfarm",
                "owner_display_name": "Other Farm",
                "owner_password": "honey1234",
            },
        )
        other = self.client("otherfarm")
        r_iso = other.post(
            "/sales/homestead/payment-type",
            data={
                "record_type": "harvest",
                "record_ids": str(h_untagged),
                "payment_type": "cash",
                "next_url": "/sales?period=all",
            },
        )
        self.assertIn("Error%3A", r_iso.headers["location"])
        self.assertEqual(
            next(h["payment_method"] for h in list_batch_harvests(bid) if h["id"] == h_untagged),
            "check",
        )

        # Re-tag POS sale as Check too and confirm filter + CSV export work
        r_pos_chk = owner.post(
            f"/sales/{pos_id}/payment-type",
            data={"payment_type": "check", "next_url": "/sales?period=all"},
        )
        self.assertEqual(r_pos_chk.status_code, 303)
        csv_resp = owner.get("/sales/export.csv?period=all")
        self.assertEqual(csv_resp.status_code, 200)
        csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        hs_csv = [r for r in csv_rows if r["source"] == "homestead"]
        self.assertEqual(len(hs_csv), 3)
        self.assertTrue(any(r["payment_type"] == "venmo" and r["sale_total"] == "68.50" for r in hs_csv))
        self.assertTrue(any(r["payment_type"] == "check" and r["sale_total"] == "55.00" for r in hs_csv))

        # Zero double-booking check:
        # 1) Market Day / POS sales_summary stays strictly POS-only (no Homestead income leaked into drawer)
        pos_summ = sales_summary(1, "2000-01-01T00:00:00", "2099-01-01T00:00:00")
        pos_only_dollars = round(pos_summ["total_cents"] / 100.0, 2)
        # 2) Schedule F Tax Books computes Homestead + POS with ZERO double-booking!
        books = build_unified_tax_books(user_id=zach_id, merchant_id=1)
        self.assertAlmostEqual(books["totals"]["homestead_income"], 165.50, places=2)
        self.assertAlmostEqual(books["totals"]["ledger_income"], pos_only_dollars, places=2)
        self.assertAlmostEqual(books["totals"]["gross_income"], round(165.50 + pos_only_dollars, 2), places=2)

    def test_inventory_open_redirect_validation(self):
        owner = self.client("zach")
        for bad in ("//evil.com", "/\\evil.com", "https://evil.com/phish"):
            r_sw = owner.post(
                "/switch-merchant",
                data={"merchant_id": str(self.mid), "next_url": bad},
            )
            self.assertEqual(r_sw.status_code, 303)
            self.assertEqual(r_sw.headers["location"], "/")
            self.assertNotIn("evil.com", r_sw.headers["location"])

            r_md = owner.post(
                "/market-day/delete",
                data={"market_date": "2026-06-01", "next_url": bad},
            )
            self.assertEqual(r_md.status_code, 303)
            self.assertTrue(r_md.headers["location"].startswith("/market-day?msg="))
            self.assertNotIn("evil.com", r_md.headers["location"])

    def test_all_time_sales_adaptive_buckets_and_year_markers(self):
        from datetime import datetime, timedelta
        import html as html_lib
        from inventory.app import local_tz
        from inventory.sales import record_cash_sale
        from shared.db import get_connection

        owner = self.client("zach")
        conn = get_connection()
        try:
            cur = conn.execute(
                "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid, name, price_cents, active, updated_at) "
                "VALUES (1, 'hist-p', 'hist-v', 'Maple Jar', 1000, 1, '2026-01-01T00:00:00')"
            )
            sku_id = int(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()

        # Multi-year span (>735 days) switches All time chart to quarters with year labels & list year dividers
        today = datetime.now(local_tz()).date()
        y_old = today.year - 3
        y_mid = today.year - 2
        record_cash_sale(1, "hist-1", [{"sku_id": sku_id, "quantity": 1}], occurred_at=f"{y_old}-10-06T15:00:00", payment_type="cash")
        record_cash_sale(1, "hist-2", [{"sku_id": sku_id, "quantity": 2}], occurred_at=f"{y_mid}-08-24T15:00:00", payment_type="venmo")
        record_cash_sale(1, "hist-3", [{"sku_id": sku_id, "quantity": 3}], occurred_at=today.isoformat() + "T14:00:00", payment_type="cash")

        resp = owner.get("/sales?period=all&limit=50")
        self.assertEqual(resp.status_code, 200)
        raw_html = resp.text
        plain = html_lib.unescape(raw_html)
        self.assertIn("Sales by quarter", plain)
        self.assertIn("Strongest quarter:", plain)
        self.assertIn(f"'{y_old % 100:02d}", plain)
        self.assertIn(f'<div class="year-sep">{y_old}</div>', raw_html)
        self.assertIn(f'<div class="year-sep">{y_mid}</div>', raw_html)
        self.assertIn(f"Oct 6, {y_old}", plain)
        self.assertIn(f"Aug 24, {y_mid}", plain)

        # Mid-span (~13 months) switches All time chart to monthly buckets
        c2 = get_connection()
        try:
            c2.execute("DELETE FROM stock_ledger WHERE sku_id = ?", (sku_id,))
            c2.execute("DELETE FROM sale_items WHERE sku_id = ?", (sku_id,))
            c2.execute("DELETE FROM sales WHERE external_id IN ('hist-1', 'hist-2', 'hist-3')")
            c2.commit()
        finally:
            c2.close()
        m_start = today - timedelta(days=400)
        record_cash_sale(1, "hist-m1", [{"sku_id": sku_id, "quantity": 2}], occurred_at=m_start.isoformat() + "T15:00:00", payment_type="cash")
        record_cash_sale(1, "hist-m2", [{"sku_id": sku_id, "quantity": 1}], occurred_at=today.isoformat() + "T15:00:00", payment_type="cash")
        resp_m = owner.get("/sales?period=all")
        self.assertEqual(resp_m.status_code, 200)
        self.assertIn("Sales by month", html_lib.unescape(resp_m.text))

    def test_inventory_valuation_kpis_and_cost_overrides(self):
        from inventory.db import get_connection
        from inventory.stock import add_ledger_entry, list_stock, set_cost_override

        owner = self.client("zach")
        # Isolate valuation test on a clean workspace with controlled SKUs
        conn = get_connection()
        try:
            conn.execute("UPDATE skus SET active = 0 WHERE merchant_id = ?", (self.mid,))
            rows_spec = [
                ("u-cost", "Honey Jar", "500 g", "HJ-1", "Honey", 1000, 400, None, "unit"),
                ("lb-bulk", "Ground Beef", "", "GB-1", "Beef", 800, None, 500, "lb_stock_lb"),
                ("u-missing", "Wax Candle", "", "WC-1", "Wax", 600, None, None, "unit"),
                ("lb-unit", "Whole Chicken", "", "CHK-1", "Poultry", 550, 300, None, "lb_stock_unit"),
                ("u-neg", "Soap Bar", "", "SB-1", "Soap", 500, 200, None, "unit"),
            ]
            ids = {}
            for puid, name, var, code, cat, price_c, z_cost, o_cost, smode in rows_spec:
                cur = conn.execute(
                    "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,"
                    " name, variant_name, sku_code, category, price_cents, zettle_cost_cents,"
                    " cost_override_cents, sell_mode, active, updated_at)"
                    " VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, 1, '2026-12-01T00:00:00')",
                    (self.mid, puid, name, var, code, cat, price_c, z_cost, o_cost, smode),
                )
                ids[code] = int(cur.lastrowid)
            conn.commit()
        finally:
            conn.close()

        add_ledger_entry(self.mid, ids["HJ-1"], 10, "initial")     # val 10000, cost 4000
        add_ledger_entry(self.mid, ids["GB-1"], 2.5, "initial")    # val 2000, cost 1250
        add_ledger_entry(self.mid, ids["WC-1"], 4, "initial")      # val 2400, cost 0 (missing)
        add_ledger_entry(self.mid, ids["CHK-1"], 5, "initial")     # excluded (lb_stock_unit)
        add_ledger_entry(self.mid, ids["SB-1"], -3, "adjustment")  # clamped to 0 (count_needed)

        html = owner.get("/inventory").text
        # Totals: value $144.00, cost $52.50, net $91.50 (63.5% est. margin)
        self.assertIn('id="kpi-val">$144.00<', html)
        self.assertIn('id="kpi-cost">$52.50<', html)
        self.assertIn('id="kpi-net">$91.50<', html)
        self.assertIn("Retail across 3 in-stock items", html)
        self.assertIn("Excludes 1 sold-by-lb item", html)
        self.assertIn("1 SKU missing cost", html)
        self.assertIn("63.5% est. margin", html)
        self.assertIn("missing costs counted as $0", html)
        # Per-SKU cost in table/mobile cards + row data attributes + modal args
        self.assertIn("Cost $4.00", html)
        self.assertIn("Cost $5.00/lb", html)
        self.assertIn('data-val-cents="10000" data-cost-cents="4000"', html)
        self.assertIn('null, 400)', html)
        self.assertIn('500, null)', html)

        # Updating cost via modal with blank quantity preserves stock count
        r_cost = owner.post(
            "/inventory/stock",
            data={
                "sku_id": str(ids["WC-1"]),
                "mode": "restock",
                "quantity": "",
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "cost_present": "1",
                "cost_dollars": "2.25",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_cost.status_code, 303)
        self.assertIn("Updated+product+settings", r_cost.headers["location"])
        wc = next(r for r in list_stock(self.mid) if r["id"] == ids["WC-1"])
        self.assertEqual(wc["on_hand"], 4)
        self.assertEqual(wc["cost_override_cents"], 225)
        self.assertEqual(wc["cost_cents"], 225)

        html2 = owner.get("/inventory").text
        self.assertIn("All 3 in-stock SKUs costed", html2)
        self.assertIn('id="kpi-cost">$61.50<', html2)
        self.assertIn('id="kpi-net">$82.50<', html2)

        # Updating stock without cost_present preserves existing manual cost override
        r_restock = owner.post(
            "/inventory/stock",
            data={
                "sku_id": str(ids["WC-1"]),
                "mode": "restock",
                "quantity": "2",
                "low_stock_threshold": "5",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_restock.status_code, 303)
        wc2 = next(r for r in list_stock(self.mid) if r["id"] == ids["WC-1"])
        self.assertEqual(wc2["on_hand"], 6)
        self.assertEqual(wc2["cost_override_cents"], 225)

        # Saving cost with restock updates both cost and stock
        r_both = owner.post(
            "/inventory/stock",
            data={
                "sku_id": str(ids["HJ-1"]),
                "mode": "restock",
                "quantity": "5",
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "cost_present": "1",
                "cost_dollars": "5.50",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_both.status_code, 303)
        hj = next(r for r in list_stock(self.mid) if r["id"] == ids["HJ-1"])
        self.assertEqual(hj["on_hand"], 15)
        self.assertEqual(hj["cost_override_cents"], 550)
        self.assertEqual(hj["zettle_cost_cents"], 400)

        # Clearing cost_dollars reverts override back to Zettle cost
        r_clear = owner.post(
            "/inventory/stock",
            data={
                "sku_id": str(ids["HJ-1"]),
                "mode": "restock",
                "quantity": "",
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "cost_present": "1",
                "cost_dollars": "",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_clear.status_code, 303)
        hj2 = next(r for r in list_stock(self.mid) if r["id"] == ids["HJ-1"])
        self.assertIsNone(hj2["cost_override_cents"])
        self.assertEqual(hj2["cost_cents"], 400)

        # Negative cost is rejected without modifying DB
        r_neg = owner.post(
            "/inventory/stock",
            data={
                "sku_id": str(ids["HJ-1"]),
                "mode": "restock",
                "quantity": "",
                "low_stock_threshold": "5",
                "cost_present": "1",
                "cost_dollars": "-1.00",
            },
            follow_redirects=False,
        )
        self.assertEqual(r_neg.status_code, 303)
        self.assertIn("Error%3A", r_neg.headers["location"])

        # Negative Est. net renders cleanly as -$... with text-red (never $-...)
        set_cost_override(self.mid, ids["HJ-1"], 2000)
        html_neg = owner.get("/inventory").text
        self.assertIn('class="big text-red" id="kpi-net">-$', html_neg)
        self.assertNotIn("$-", html_neg)


if __name__ == "__main__":
    unittest.main()
