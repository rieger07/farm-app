from datetime import datetime, timezone
import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from inventory.cogs import (
    convert_unit,
    copy_sku_recipe,
    create_consumable,
    get_all_sku_costs_map,
    get_consumable,
    list_consumable_history,
    normalize_unit,
    record_consumable_purchase,
    save_sku_recipe,
)
from inventory.db import get_connection
from inventory.marketplaces import save_market_day, save_marketplace
from inventory.merchants import MANAGER, add_member, get_cogs_enabled
from inventory.seed import seed
from inventory.stock import add_ledger_entry, list_stock, set_cost_override
from inventory.sync import import_purchase
from shared.auth import create_user
from shared.tz import local_today_iso


class CogsTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self._prev_db = os.environ.get("FARM_DB_PATH")
        os.environ["FARM_DB_PATH"] = os.path.join(self._dir.name, "cogs_test.db")
        self.mid = seed()
        from inventory.app import app

        self.app = app

    def tearDown(self):
        if self._prev_db is None:
            os.environ.pop("FARM_DB_PATH", None)
        else:
            os.environ["FARM_DB_PATH"] = self._prev_db
        self._dir.cleanup()

    def client(self, user: str, password: str = "honey1234") -> TestClient:
        c = TestClient(self.app, follow_redirects=False)
        r = c.post("/login", data={"username": user, "password": password})
        self.assertEqual(r.status_code, 303)
        return c

    def _sku_id(self, sku_code: str) -> int:
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT id FROM skus WHERE merchant_id = ? AND sku_code = ?",
                (self.mid, sku_code),
            ).fetchone()
            assert row is not None
            return int(row["id"])
        finally:
            conn.close()

    def test_opt_in_default_off_and_role_permissions(self):
        self.assertFalse(get_cogs_enabled(self.mid))
        zach = self.client("zach")
        marty = self.client("marty")

        # Disabled by default: nav, Inventory, and Insights show zero COGS clutter
        inv_off = zach.get("/inventory").text
        ins_off = zach.get("/insights").text
        self.assertNotIn('href="/costs"', inv_off)
        self.assertNotIn("cogs-deduct-box", inv_off)
        self.assertNotIn("Product profit", ins_off)
        self.assertEqual(zach.get("/costs").headers["location"], "/settings#product-costs")

        # Enable COGS in Settings (Owner only)
        r_on = zach.post("/settings/cogs", data={"enabled": "1"})
        self.assertEqual(r_on.status_code, 303)
        self.assertTrue(get_cogs_enabled(self.mid))

        inv_on = zach.get("/inventory").text
        self.assertIn('href="/costs"', inv_on)
        self.assertIn("cogs-deduct-box", inv_on)
        costs_page = zach.get("/costs")
        self.assertEqual(costs_page.status_code, 200)
        self.assertIn("Product Costs &amp; Supplies", costs_page.text)
        self.assertIn('<span>Unit cost ($ per <span id="sup-unit-span">each</span>)</span>', costs_page.text)
        self.assertIn('<span>Starting count (<span id="sup-init-unit">each</span>)</span>', costs_page.text)
        self.assertIn('<span>Low-stock alert at (<span id="sup-thresh-unit">each</span>)</span>', costs_page.text)
        self.assertIn('<span>Quantity (<span id="sup-adj-unit">each</span>)</span>', costs_page.text)
        self.assertIn('class="modal-section hist-box"', costs_page.text)

        # Manager also gets access when COGS is enabled
        mgr_user = create_user("casey", "honey1234", "Casey")
        add_member(self.mid, mgr_user["id"], MANAGER)
        casey = self.client("casey")
        self.assertEqual(casey.get("/costs").status_code, 200)
        self.assertIn('href="/costs"', casey.get("/inventory").text)

        # Staff (Marty) remains restricted to Market day & Quick sale only
        self.assertEqual(marty.get("/costs").headers["location"], "/quick-sale")
        self.assertNotIn('href="/costs"', marty.get("/quick-sale").text)

        # Turning COGS off preserves saved supplies while hiding UI again
        c = create_consumable(self.mid, "Saved Jar", base_unit="each", unit_cost_mills=750)
        zach.post("/settings/cogs", data={"enabled": "0"})
        self.assertFalse(get_cogs_enabled(self.mid))
        self.assertNotIn('href="/costs"', zach.get("/inventory").text)
        self.assertEqual(zach.get("/costs").headers["location"], "/settings#product-costs")
        self.assertIsNotNone(get_consumable(self.mid, c["id"]))

    def test_unit_conversions_and_incompatible_rejection(self):
        self.assertEqual(normalize_unit("fl oz"), "fl_oz")
        self.assertEqual(normalize_unit("lbs"), "lb")
        self.assertAlmostEqual(convert_unit(8, "oz", "lb"), 0.5, places=6)
        self.assertAlmostEqual(convert_unit(1, "kg", "g"), 1000.0, places=6)
        self.assertAlmostEqual(convert_unit(1, "gal", "fl_oz"), 128.0, places=4)
        self.assertAlmostEqual(convert_unit(2, "ft", "in"), 24.0, places=6)
        self.assertEqual(convert_unit(5, "each", "each"), 5.0)
        with self.assertRaises(ValueError):
            convert_unit(1, "oz", "fl_oz")

    def test_consumable_wac_latest_cost_and_undo_replay(self):
        zach = self.client("zach")
        zach.post("/settings/cogs", data={"enabled": "1"})

        # Tracked supply created from pack purchase with shipping: 24 jars for $15.60 + $2.40 = $18.00 ($0.75/jar)
        jar = create_consumable(
            self.mid,
            "250g Glass Jar",
            category="Packaging",
            supplier="Fillmore",
            base_unit="each",
            track_stock=True,
            low_stock_threshold=15,
            pack_qty=24,
            pack_unit="each",
            pack_item_cost_cents=1560,
            pack_shipping_cents=240,
        )
        self.assertEqual(jar["on_hand"], 24)
        self.assertEqual(jar["unit_cost_mills"], 750)

        # Reduce on hand to 10 via adjustment
        zach.post(
            f"/costs/consumables/{jar['id']}/stock",
            data={"mode": "set", "quantity": "10", "note": "Counted shelf"},
        )
        self.assertEqual(get_consumable(self.mid, jar["id"])["on_hand"], 10)

        # Log purchase of 30 jars at $28.50 ($0.95/jar) -> WAC = (10*750 + 30*950)/40 = 900 mills
        r_pur = zach.post(
            f"/costs/consumables/{jar['id']}/purchase",
            data={
                "quantity": "30",
                "unit": "each",
                "item_cost": "28.50",
                "shipping": "0",
                "vendor": "Fillmore",
                "note": "Price hike order",
            },
        )
        self.assertEqual(r_pur.status_code, 303)
        jar_after = get_consumable(self.mid, jar["id"])
        self.assertEqual(jar_after["on_hand"], 40)
        self.assertEqual(jar_after["unit_cost_mills"], 900)
        self.assertEqual(jar_after["last_unit_cost_mills"], 950)

        # Undo that second purchase entry -> replays ledger back to 10 on hand & 750 mills!
        hist = list_consumable_history(self.mid, jar["id"])
        latest_entry_id = hist[0]["id"]
        r_del = zach.post(f"/costs/consumables/ledger/{latest_entry_id}/delete")
        self.assertEqual(r_del.status_code, 303)
        jar_undone = get_consumable(self.mid, jar["id"])
        self.assertEqual(jar_undone["on_hand"], 10)
        self.assertEqual(jar_undone["unit_cost_mills"], 750)
        self.assertEqual(jar_undone["last_unit_cost_mills"], 750)

        # Negative stock reset on next purchase: drop to -2, then buy 10 @ $1.10 -> resets cleanly to 1100 mills
        zach.post(
            f"/costs/consumables/{jar['id']}/stock",
            data={"mode": "set", "quantity": "-2", "note": "Oversold count"},
        )
        record_consumable_purchase(
            self.mid, jar["id"], quantity=10, unit="each", item_cost_cents=1100
        )
        jar_reset = get_consumable(self.mid, jar["id"])
        self.assertEqual(jar_reset["on_hand"], 8)
        self.assertEqual(jar_reset["unit_cost_mills"], 1100)

        # Untracked supply: Latest Cost only, stock stays 0
        lbl = create_consumable(
            self.mid, "Farm Label", base_unit="each", track_stock=False, unit_cost_mills=50
        )
        record_consumable_purchase(
            self.mid, lbl["id"], quantity=500, unit="each", item_cost_cents=3250
        )
        lbl_after = get_consumable(self.mid, lbl["id"])
        self.assertEqual(lbl_after["on_hand"], 0)
        self.assertEqual(lbl_after["unit_cost_mills"], 65)
        self.assertEqual(lbl_after["unit_cost_display"], "$0.065")

    def test_recipe_builder_batch_yield_flat_copy_and_inline_api(self):
        zach = self.client("zach")
        zach.post("/settings/cogs", data={"enabled": "1"})

        wax = create_consumable(self.mid, "Beeswax", base_unit="lb", unit_cost_mills=8000)
        wick = create_consumable(self.mid, "Cotton Wick", base_unit="each", unit_cost_mills=150)
        tin = create_consumable(self.mid, "Candle Tin", base_unit="each", unit_cost_mills=850)

        # Inline JSON supply creation (simulating "+ New supply" inside Recipe modal)
        r_inline = zach.post(
            "/api/costs/consumables",
            json={
                "name": "Lavender Oil",
                "base_unit": "fl_oz",
                "entry_mode": "direct",
                "unit_cost": "1.20",
                "track_stock": "0",
            },
        )
        self.assertEqual(r_inline.status_code, 200)
        oil = r_inline.json()["consumable"]
        self.assertEqual(oil["unit_cost_mills"], 1200)

        candle_id = self._sku_id("BW-001")
        # Batch of 8 candles: 1 lb wax ($8) + 8 wicks ($1.20) + 8 tins ($6.80) + 4 fl_oz oil ($4.80) = $20.80 / 8 = $2.60 + $0.25 flat = $2.85
        r_save = zach.post(
            f"/costs/recipes/{candle_id}",
            data={
                "yield_qty": "8",
                "flat_cost": "0.25",
                "notes": "8-tin pouring batch",
                "items_json": json.dumps(
                    [
                        {"consumable_id": wax["id"], "quantity": 16, "unit": "oz"},
                        {"consumable_id": wick["id"], "quantity": 8, "unit": "each"},
                        {"consumable_id": tin["id"], "quantity": 8, "unit": "each"},
                        {"consumable_id": oil["id"], "quantity": 4, "unit": "fl_oz"},
                    ]
                ),
            },
        )
        self.assertEqual(r_save.status_code, 303)
        costs = get_all_sku_costs_map(self.mid)
        candle_cost = costs[candle_id]
        self.assertTrue(candle_cost["has_cost"])
        self.assertEqual(candle_cost["unit_cost_mills"], 2850)
        self.assertEqual(candle_cost["profit_cents"], 315)
        self.assertEqual(candle_cost["margin_pct"], 52.5)

        # 1-click Copy recipe to another SKU
        other_id = self._sku_id("WF-250")
        r_copy = zach.post(
            f"/costs/recipes/{other_id}/copy",
            data={"source_sku_id": str(candle_id)},
        )
        self.assertEqual(r_copy.status_code, 303)
        copied = get_all_sku_costs_map(self.mid)[other_id]
        self.assertEqual(copied["unit_cost_mills"], 2850)
        self.assertEqual(len(copied["items"]), 4)

        # Flat-only resold item & clearing build
        comb_id = self._sku_id("CH-200")
        save_sku_recipe(self.mid, comb_id, flat_cost_cents=450, items=[])
        self.assertEqual(get_all_sku_costs_map(self.mid)[comb_id]["unit_cost_mills"], 4500)
        save_sku_recipe(self.mid, comb_id, flat_cost_cents=0, items=[])
        self.assertFalse(get_all_sku_costs_map(self.mid)[comb_id]["has_cost"])

    def test_inventory_restock_deduction_negative_and_reversal(self):
        zach = self.client("zach")
        zach.post("/settings/cogs", data={"enabled": "1"})

        jar = create_consumable(
            self.mid,
            "Honey Jar 250g",
            base_unit="each",
            track_stock=True,
            unit_cost_mills=700,
            initial_qty=5,
        )
        lbl = create_consumable(
            self.mid,
            "Honey Label",
            base_unit="each",
            track_stock=False,
            unit_cost_mills=50,
        )
        wf_id = self._sku_id("WF-250")
        set_cost_override(self.mid, wf_id, 200)
        inv_before_recipe = zach.get("/inventory").text
        self.assertIn("Cost $2.00", inv_before_recipe)
        self.assertIn('id="kpi-cost">$128.00<', inv_before_recipe)

        save_sku_recipe(
            self.mid,
            wf_id,
            yield_qty=1,
            items=[
                {"consumable_id": jar["id"], "quantity": 1, "unit": "each"},
                {"consumable_id": lbl["id"], "quantity": 1, "unit": "each"},
            ],
        )

        inv_html = zach.get("/inventory").text
        self.assertIn("Cost $0.75", inv_html)
        self.assertNotIn("Cost $2.00", inv_html)
        self.assertIn('id="kpi-cost">$48.00<', inv_html)
        self.assertIn("Honey Jar 250g", inv_html)

        # Restock +8 with deduct_supplies checked -> jar stock drops 5 -> -3 (never blocked!)
        r_restock = zach.post(
            "/inventory/stock",
            data={
                "sku_id": str(wf_id),
                "mode": "restock",
                "quantity": "8",
                "low_stock_threshold": "10",
                "sell_mode": "unit",
                "deduct_supplies": "1",
                "note": "Bottled batch #12",
            },
        )
        self.assertEqual(r_restock.status_code, 303)
        self.assertIn("deducted", r_restock.headers["location"].lower())
        self.assertEqual(get_consumable(self.mid, jar["id"])["on_hand"], -3)
        self.assertEqual(get_consumable(self.mid, lbl["id"])["on_hand"], 0)

        # Deleting a restock supply deduction directly on Supplies is blocked
        hist_supply = list_consumable_history(self.mid, jar["id"])
        prod_entry = next(h for h in hist_supply if h["reason"] == "production")
        r_blk = zach.post(f"/costs/consumables/ledger/{prod_entry['id']}/delete")
        self.assertIn("Error", r_blk.headers["location"])

        # Deleting the Inventory restock entry reverses the linked supply deduction (restores jar -3 -> 5)
        hist_sku = zach.get(f"/api/stock/{wf_id}/history").json()["entries"]
        restock_ledger_id = hist_sku[0]["id"]
        r_undo = zach.post(f"/inventory/stock/ledger/{restock_ledger_id}/delete")
        self.assertEqual(r_undo.status_code, 303)
        self.assertIn("reversed", r_undo.headers["location"].lower())
        self.assertEqual(get_consumable(self.mid, jar["id"])["on_hand"], 5)

        # Restocking with deduct_supplies omitted leaves jar stock untouched
        zach.post(
            "/inventory/stock",
            data={
                "sku_id": str(wf_id),
                "mode": "restock",
                "quantity": "4",
                "low_stock_threshold": "10",
                "sell_mode": "unit",
            },
        )
        self.assertEqual(get_consumable(self.mid, jar["id"])["on_hand"], 5)

    def test_historical_sale_snapshots_estimated_fallback_and_insights(self):
        zach = self.client("zach")
        zach.post("/settings/cogs", data={"enabled": "1"})

        jar = create_consumable(
            self.mid, "Jar", base_unit="each", track_stock=False, unit_cost_mills=2500
        )
        wf_id = self._sku_id("WF-250")
        save_sku_recipe(
            self.mid,
            wf_id,
            yield_qty=1,
            items=[{"consumable_id": jar["id"], "quantity": 1, "unit": "each"}],
        )

        # Quick Sale snapshots 2500 mills
        r_qs = zach.post(
            "/api/cash-sale",
            json={
                "client_uuid": "cogs-snap-1",
                "items": [{"sku_id": wf_id, "quantity": 2}],
                "payment_type": "cash",
                "cash_received_cents": 1600,
            },
        )
        self.assertEqual(r_qs.status_code, 200)
        sale1_id = r_qs.json()["sale_id"]

        # Create a lb_stock_unit SKU and import a Zettle purchase (4.0 lb @ $5.50/lb, unit cost $9.00/bird)
        conn = get_connection()
        try:
            now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
            chk_id = int(
                conn.execute(
                    "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,"
                    " name, variant_name, sku_code, category, price_cents, sell_mode, updated_at)"
                    " VALUES (?, 'zp-chk', 'zv-chk', 'Whole Chicken', 'Per lb', 'CHK-LB', 'Poultry', 550, 'lb_stock_unit', ?)",
                    (self.mid, now_iso),
                ).lastrowid
            )
            conn.commit()
        finally:
            conn.close()

        bag = create_consumable(
            self.mid, "Shrink Bag", base_unit="each", track_stock=False, unit_cost_mills=500
        )
        save_sku_recipe(
            self.mid,
            chk_id,
            flat_cost_cents=850,
            items=[{"consumable_id": bag["id"], "quantity": 1, "unit": "each"}],
        )
        conn = get_connection()
        try:
            import_purchase(
                conn,
                self.mid,
                {
                    "purchaseUUID": "z-chk-1",
                    "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "amount": 2200,
                    "payments": [{"type": "IZETTLE_CARD", "amount": 2200}],
                    "products": [
                        {
                            "productUuid": "zp-chk",
                            "variantUuid": "zv-chk",
                            "name": "Whole Chicken",
                            "variantName": "Per lb",
                            "quantity": "4",
                            "unitPrice": 550,
                        }
                    ],
                },
                "2020-01-01T00:00:00",
            )
            conn.commit()
        finally:
            conn.close()

        # Price hike on Jar from $2.50 -> $4.00 AFTER Sale 1
        record_consumable_purchase(
            self.mid, jar["id"], quantity=10, unit="each", item_cost_cents=4000
        )
        r_qs2 = zach.post(
            "/api/cash-sale",
            json={
                "client_uuid": "cogs-snap-2",
                "items": [{"sku_id": wf_id, "quantity": 1}],
                "payment_type": "cash",
                "cash_received_cents": 800,
            },
        )
        sale2_id = r_qs2.json()["sale_id"]

        conn = get_connection()
        try:
            snap1 = conn.execute(
                "SELECT unit_cost_mills FROM sale_items WHERE sale_id = ?", (sale1_id,)
            ).fetchone()["unit_cost_mills"]
            snap2 = conn.execute(
                "SELECT unit_cost_mills FROM sale_items WHERE sale_id = ?", (sale2_id,)
            ).fetchone()["unit_cost_mills"]
            snap_chk = conn.execute(
                "SELECT unit_cost_mills FROM sale_items WHERE sku_id = ?", (chk_id,)
            ).fetchone()["unit_cost_mills"]
        finally:
            conn.close()

        self.assertEqual(snap1, 2500)
        self.assertEqual(snap2, 4000)
        self.assertEqual(snap_chk, 9000)

        # Tag today as a market day to verify Marketplace comparison includes True Net (after COGS + booth)
        mp_id = save_marketplace(self.mid, "Saturday Stand", booth_fee_cents=2000, travel_cost_cents=0)
        today_local = local_today_iso()
        save_market_day(self.mid, today_local, mp_id)

        ins_html = zach.get("/insights?period=week").text
        self.assertIn("Product profit &amp; margins", ins_html)
        self.assertIn("Gross profit", ins_html)
        self.assertIn("Estimated history", ins_html)
        self.assertIn("True Net", ins_html)

    def _create_sku(self, name: str, sku_code: str, price_cents: int, category: str = "Honey") -> int:
        conn = get_connection()
        try:
            now_iso = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
            sid = int(
                conn.execute(
                    "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,"
                    " name, variant_name, sku_code, category, price_cents, sell_mode, updated_at)"
                    " VALUES (?, ?, ?, ?, '16 oz', ?, ?, ?, 'unit', ?)",
                    (self.mid, f"zp-{sku_code}", f"zv-{sku_code}", name, sku_code, category, price_cents, now_iso),
                ).lastrowid
            )
            conn.commit()
            return sid
        finally:
            conn.close()

    def _on_hand(self, sku_id: int) -> float:
        rows = {r["id"]: r["on_hand"] for r in list_stock(self.mid)}
        return rows[sku_id]

    def test_combination_product_build_cost_propagation_and_cycles(self):
        zach = self.client("zach")
        zach.post("/settings/cogs", data={"enabled": "1"})

        jar = create_consumable(
            self.mid, "16oz Honey Jar", base_unit="each", track_stock=True, unit_cost_mills=1000, initial_qty=50
        )
        lid = create_consumable(
            self.mid, "Gold Lid", base_unit="each", track_stock=False, unit_cost_mills=250
        )
        box = create_consumable(
            self.mid, "5-Jar Gift Box", base_unit="each", track_stock=True, unit_cost_mills=1500, initial_qty=10
        )

        # 5 flavored honey SKUs: 2 recipe-built, 2 manual override, 1 uncosted
        lav_id = self._create_sku("Lavender Honey", "HNY-LAV", 1400)
        cin_id = self._create_sku("Cinnamon Honey", "HNY-CIN", 1400)
        gin_id = self._create_sku("Ginger Honey", "HNY-GIN", 1400)
        lem_id = self._create_sku("Lemon Honey", "HNY-LEM", 1400)
        van_id = self._create_sku("Vanilla Honey", "HNY-VAN", 1400)
        pack_id = self._create_sku("Honey Variety 5-Pack", "HNY-PACK5", 6500)
        pack_copy_id = self._create_sku("Honey Variety 5-Pack Copy", "HNY-PACK5C", 6500)
        basket_id = self._create_sku("Ultimate Gift Basket", "GFT-BSK", 8500, category="Bundles")

        # Recipe-built jars: $1.00 jar + $0.25 lid + $3.00 flat = $4.25 each (4250 mills)
        for sid in (lav_id, cin_id):
            save_sku_recipe(
                self.mid,
                sid,
                flat_cost_cents=300,
                items=[
                    {"consumable_id": jar["id"], "quantity": 1, "unit": "each"},
                    {"consumable_id": lid["id"], "quantity": 1, "unit": "each"},
                ],
            )
        # Manual cost override jars: $5.00 each
        set_cost_override(self.mid, gin_id, 500)
        set_cost_override(self.mid, lem_id, 500)
        # van_id stays uncosted

        # Save Variety 5-Pack via POST /costs/recipes/{id}
        r_save = zach.post(
            f"/costs/recipes/{pack_id}",
            data={
                "yield_qty": "1",
                "flat_cost": "0.50",
                "notes": "5 flavored 16oz jars in gift box",
                "items_json": json.dumps([{"consumable_id": box["id"], "quantity": 1, "unit": "each"}]),
                "components_json": json.dumps(
                    [
                        {"component_sku_id": lav_id, "quantity": 1},
                        {"component_sku_id": cin_id, "quantity": 1},
                        {"component_sku_id": gin_id, "quantity": 1},
                        {"component_sku_id": lem_id, "quantity": 1},
                        {"component_sku_id": van_id, "quantity": 1},
                    ]
                ),
            },
        )
        self.assertEqual(r_save.status_code, 303)
        costs = get_all_sku_costs_map(self.mid)
        pack_cost = costs[pack_id]
        # 2*4.25 (8.50) + 2*5.00 (10.00) + 0 (uncosted van) + 1.50 box + 0.50 flat = 20.50
        self.assertTrue(pack_cost["has_build"])
        self.assertTrue(pack_cost["has_cost"])
        self.assertEqual(pack_cost["uncosted_component_count"], 1)
        self.assertEqual(pack_cost["unit_cost_mills"], 20500)
        self.assertEqual(pack_cost["profit_cents"], 4450)
        self.assertEqual(pack_cost["margin_pct"], 68.5)

        # Costs page renders component summary & uncosted warning
        costs_html = zach.get("/costs").text
        self.assertIn("5 products + 1 supply", costs_html)
        self.assertIn("1 component uncosted", costs_html)
        self.assertIn("Component Products", costs_html)

        # Multi-level nesting: Gift Basket -> Variety 5-Pack + $2.00 flat = $22.50
        save_sku_recipe(
            self.mid,
            basket_id,
            flat_cost_cents=200,
            components=[{"component_sku_id": pack_id, "quantity": 1}],
        )
        self.assertEqual(get_all_sku_costs_map(self.mid)[basket_id]["unit_cost_mills"], 22500)

        # Supply price update propagates automatically through both levels
        # Lid jumps from $0.25 -> $1.25 (+$1.00/jar -> +$2.00/pack -> +$2.00/basket)
        record_consumable_purchase(
            self.mid, lid["id"], quantity=100, unit="each", item_cost_cents=12500
        )
        propagated = get_all_sku_costs_map(self.mid)
        self.assertEqual(propagated[lav_id]["unit_cost_mills"], 5250)
        self.assertEqual(propagated[pack_id]["unit_cost_mills"], 22500)
        self.assertEqual(propagated[basket_id]["unit_cost_mills"], 24500)

        # Copy recipe preserves component products
        copied = copy_sku_recipe(self.mid, pack_id, pack_copy_id)
        self.assertEqual(len(copied["components"]), 5)
        self.assertEqual(copied["unit_cost_mills"], 22500)

        # Cycle rejections: self, 2-hop, 3-hop, and via copy
        with self.assertRaises(ValueError):
            save_sku_recipe(self.mid, lav_id, components=[{"component_sku_id": lav_id, "quantity": 1}])
        with self.assertRaises(ValueError):
            save_sku_recipe(self.mid, lav_id, components=[{"component_sku_id": pack_id, "quantity": 1}])
        with self.assertRaises(ValueError):
            save_sku_recipe(self.mid, lav_id, components=[{"component_sku_id": basket_id, "quantity": 1}])
        with self.assertRaises(ValueError):
            copy_sku_recipe(self.mid, basket_id, pack_id)

        # Clearing a build removes both supplies and components
        cleared = save_sku_recipe(self.mid, pack_copy_id, flat_cost_cents=0, items=[], components=[])
        self.assertFalse(cleared["has_build"])
        self.assertFalse(cleared["has_cost"])
        self.assertEqual(cleared["components"], [])

    def test_combination_product_assembly_deduction_and_reversal(self):
        zach = self.client("zach")
        zach.post("/settings/cogs", data={"enabled": "1"})

        jar = create_consumable(
            self.mid, "16oz Jar", base_unit="each", track_stock=True, unit_cost_mills=1000, initial_qty=50
        )
        box = create_consumable(
            self.mid, "5-Jar Box", base_unit="each", track_stock=True, unit_cost_mills=2000, initial_qty=10
        )

        # 5 flavored honey SKUs (seed 4 with stock 5, leave 1 at stock 2 so restock drives it negative!)
        lav_id = self._create_sku("Lavender Honey", "A-LAV", 1400)
        cin_id = self._create_sku("Cinnamon Honey", "A-CIN", 1400)
        gin_id = self._create_sku("Ginger Honey", "A-GIN", 1400)
        lem_id = self._create_sku("Lemon Honey", "A-LEM", 1400)
        van_id = self._create_sku("Vanilla Honey", "A-VAN", 1400)
        pack_id = self._create_sku("Variety 5-Pack", "A-PACK5", 6500)

        for sid in (lav_id, cin_id, gin_id, lem_id, van_id):
            save_sku_recipe(
                self.mid,
                sid,
                flat_cost_cents=400,
                items=[{"consumable_id": jar["id"], "quantity": 1, "unit": "each"}],
            )
            init_qty = 2 if sid == van_id else 5
            add_ledger_entry(self.mid, sid, init_qty, "initial", "Bottled stock")

        save_sku_recipe(
            self.mid,
            pack_id,
            yield_qty=1,
            items=[{"consumable_id": box["id"], "quantity": 1, "unit": "each"}],
            components=[
                {"component_sku_id": lav_id, "quantity": 1},
                {"component_sku_id": cin_id, "quantity": 1},
                {"component_sku_id": gin_id, "quantity": 1},
                {"component_sku_id": lem_id, "quantity": 1},
                {"component_sku_id": van_id, "quantity": 1},
            ],
        )

        # Restock +3 Variety 5-Packs with deduct_supplies=1
        r_restock = zach.post(
            "/inventory/stock",
            data={
                "sku_id": str(pack_id),
                "mode": "restock",
                "quantity": "3",
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "deduct_supplies": "1",
                "note": "Assembled for Saturday market",
            },
        )
        self.assertEqual(r_restock.status_code, 303)
        self.assertIn("products", r_restock.headers["location"].lower())
        self.assertEqual(self._on_hand(pack_id), 3)
        self.assertEqual(self._on_hand(lav_id), 2)
        self.assertEqual(self._on_hand(cin_id), 2)
        self.assertEqual(self._on_hand(gin_id), 2)
        self.assertEqual(self._on_hand(lem_id), 2)
        self.assertEqual(self._on_hand(van_id), -1)  # negative stock allowed!
        self.assertEqual(get_consumable(self.mid, box["id"])["on_hand"], 7)
        # Raw honey jar supplies are NOT double-deducted!
        self.assertEqual(get_consumable(self.mid, jar["id"])["on_hand"], 50)

        # Direct deletion of a component SKU's assembly deduction row is blocked
        lav_hist = zach.get(f"/api/stock/{lav_id}/history").json()["entries"]
        comp_entry = next(e for e in lav_hist if e["delta"] == -3)
        self.assertFalse(comp_entry["can_delete"])
        r_blk = zach.post(f"/inventory/stock/ledger/{comp_entry['id']}/delete")
        self.assertIn("Error", r_blk.headers["location"])

        # Deleting the parent restock entry reverses all 5 component SKU deductions + gift box supply
        pack_hist = zach.get(f"/api/stock/{pack_id}/history").json()["entries"]
        parent_entry_id = pack_hist[0]["id"]
        r_undo = zach.post(f"/inventory/stock/ledger/{parent_entry_id}/delete")
        self.assertEqual(r_undo.status_code, 303)
        self.assertIn("5+component", r_undo.headers["location"].lower())
        self.assertIn("1+supply", r_undo.headers["location"].lower())
        self.assertEqual(self._on_hand(pack_id), 0)
        self.assertEqual(self._on_hand(lav_id), 5)
        self.assertEqual(self._on_hand(van_id), 2)
        self.assertEqual(get_consumable(self.mid, box["id"])["on_hand"], 10)

        # Pre-assembled packs: restock without deduct_supplies & set exact count do NOT deduct components
        zach.post(
            "/inventory/stock",
            data={
                "sku_id": str(pack_id),
                "mode": "restock",
                "quantity": "2",
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "note": "Already assembled earlier",
            },
        )
        zach.post(
            "/inventory/stock",
            data={
                "sku_id": str(pack_id),
                "mode": "set",
                "quantity": "4",
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "deduct_supplies": "1",
            },
        )
        self.assertEqual(self._on_hand(lav_id), 5)
        self.assertEqual(get_consumable(self.mid, box["id"])["on_hand"], 10)

        # Quick Sale snapshots combined unit_cost_mills and stays frozen after later price hike
        # Current cost: 5 * ($1.00 jar + $4.00 flat) + $2.00 box = $27.00 (27000 mills)
        r_sale = zach.post(
            "/api/cash-sale",
            json={
                "client_uuid": "combo-snap-1",
                "items": [{"sku_id": pack_id, "quantity": 1}],
                "payment_type": "cash",
                "cash_received_cents": 6500,
            },
        )
        self.assertEqual(r_sale.status_code, 200)
        sale_id = r_sale.json()["sale_id"]

        # Price hike on box from $2.00 -> $5.00
        record_consumable_purchase(
            self.mid, box["id"], quantity=10, unit="each", item_cost_cents=5000
        )
        conn = get_connection()
        try:
            snap = conn.execute(
                "SELECT unit_cost_mills FROM sale_items WHERE sale_id = ?", (sale_id,)
            ).fetchone()["unit_cost_mills"]
        finally:
            conn.close()
        self.assertEqual(snap, 27000)
        # Live cost reflects new box WAC: (10*2000 + 10*5000)/20 = 3500 -> 25000 + 3500 = 28500
        self.assertEqual(get_all_sku_costs_map(self.mid)[pack_id]["unit_cost_mills"], 28500)


if __name__ == "__main__":
    unittest.main()
