import os
import tempfile
import unittest
from datetime import date, timezone

from fastapi.testclient import TestClient

from homestead.database import (
    add_batch_harvest,
    add_batch_sale,
    init_db,
    save_batch,
    save_customer,
)
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.insights import suggest_pack_list
from inventory.markets import save_market_day, save_marketplace
from inventory.merchants import create_merchant
from inventory.sales import market_insights, record_cash_sale, sales_summary
from inventory.seasonal import seasonal_product_performance
from shared.auth import create_user


class SeasonalInsightsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = os.environ.get("FARM_DB_PATH")
        self.prev_sec = os.environ.get("INVENTORY_COOKIE_SECURE")
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "seasonal.db")
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        init_db()
        init_inventory_db()
        u = create_user("zach", "secret-pass", display_name="Zach", is_admin=True)
        self.uid = int(u["id"])
        self.mid = create_merchant("Zach's Farm", self.uid)
        self.client = TestClient(inventory_app)
        r = self.client.post(
            "/login",
            data={"username": "zach", "password": "secret-pass"},
            follow_redirects=False,
        )
        self.assertEqual(r.status_code, 303)

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("FARM_DB_PATH", None)
        else:
            os.environ["FARM_DB_PATH"] = self.prev_db
        if self.prev_sec is None:
            os.environ.pop("INVENTORY_COOKIE_SECURE", None)
        else:
            os.environ["INVENTORY_COOKIE_SECURE"] = self.prev_sec
        self.tmp.cleanup()

    def _add_sku(
        self,
        name: str,
        price_cents: int,
        *,
        category: str = "",
        initial_qty: int | None = 100,
        sell_mode: str = "unit",
    ) -> int:
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                INSERT INTO skus (
                    merchant_id, zettle_product_uuid, zettle_variant_uuid,
                    name, variant_name, sku_code, category, price_cents,
                    active, show_in_quick_sale, sell_mode, item_type, updated_at
                ) VALUES (?, ?, '', ?, '', '', ?, ?, 1, 1, ?, 'product', '2026-01-01T00:00:00')
                """,
                (self.mid, f"sku-{name.lower().replace(' ', '-')}", name, category, price_cents, sell_mode),
            )
            sid = int(cur.lastrowid)
            if initial_qty is not None:
                conn.execute(
                    "INSERT INTO stock_ledger (merchant_id, sku_id, delta, reason, created_at)"
                    " VALUES (?, ?, ?, 'initial', '2025-01-01T00:00:00')",
                    (self.mid, sid, int(initial_qty)),
                )
            conn.commit()
            return sid
        finally:
            conn.close()

    def test_uneven_market_days_normalization_staple_month_heatmap_and_sources(self):
        # Uneven schedule: 10 Summer market days vs 2 Winter market days
        eggs = self._add_sku("Farm Eggs", 500, category="Eggs", initial_qty=500)
        yarn = self._add_sku("Alpaca Yarn", 2000, category="Fiber", initial_qty=200)
        honey = self._add_sku("Fall Honey", 1000, category="Pantry", initial_qty=200)

        # 10 Summer days (Jun/Jul/Aug 2025): Eggs $10/day (2 units), Yarn $10/day (0.5 -> alternating 1 and 0)
        for i in range(10):
            day_iso = f"2025-06-{i + 1:02d}T12:00:00"
            items = [{"sku_id": eggs, "quantity": 2}]
            if i % 2 == 0:
                items.append({"sku_id": yarn, "quantity": 1})
            record_cash_sale(self.mid, f"sum-{i}", items, occurred_at=day_iso, created_by=self.uid)

        # 2 Winter days (Dec 10 & Dec 15 2025): Eggs $10/day (2 units -> staple!), Yarn $40/day (2 units -> 4x summer rate!)
        for i, d_num in enumerate((10, 15)):
            record_cash_sale(
                self.mid,
                f"win-{i}",
                [{"sku_id": eggs, "quantity": 2}, {"sku_id": yarn, "quantity": 2}],
                occurred_at=f"2025-12-{d_num:02d}T12:00:00",
                created_by=self.uid,
            )

        # 2 Fall days (Nov 10 & Nov 20 2025): Honey $30/day (3 units) + Eggs $10/day (2 units)
        for i, d_num in enumerate((10, 20)):
            record_cash_sale(
                self.mid,
                f"fall-{i}",
                [{"sku_id": eggs, "quantity": 2}, {"sku_id": honey, "quantity": 3}],
                occurred_at=f"2025-11-{d_num:02d}T12:00:00",
                created_by=self.uid,
            )

        # Marketplace tag: assign only 2025-11-20 and 2025-12-10 to Farmers Market
        mp_id = save_marketplace(self.mid, "Downtown Market")
        save_market_day(self.mid, "2025-11-20", mp_id)
        save_market_day(self.mid, "2025-12-10", mp_id)

        # Multi-year Homestead batches of same species ("Turkey 2024" & "Thanksgiving 2025") should roll up together
        cid = save_customer(self.uid, "Priya")
        b24 = save_batch(
            {
                "name": "Turkey 2024",
                "species": "turkey chicks",
                "start_date": "2024-06-01",
                "quantity": 10,
                "lifecycle_type": "direct_arrival",
                "sale_price_per_lb": 7.5,
            },
            user_id=self.uid,
        )
        add_batch_sale(b24, "2024-11-18", "Customer Sale", weight_lbs=30.0, revenue=225.0, payment_method="cash", customer_id=cid)
        b25 = save_batch(
            {
                "name": "Thanksgiving 2025",
                "species": "turkey chicks",
                "start_date": "2025-06-01",
                "quantity": 10,
                "lifecycle_type": "direct_arrival",
                "sale_price_per_lb": 7.5,
            },
            user_id=self.uid,
        )
        add_batch_harvest(b25, "2025-11-20", 1, 18.0, 15.0, for_sale=True)
        # Update paid harvest for b25
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE batch_harvests SET customer_id = ?, payment_status = 'paid', pickup_status = 'picked_up', actual_sale_price = 135.0, paid_at = '2025-11-22' WHERE batch_id = ?",
                (cid, b25),
            )
            conn.commit()
        finally:
            conn.close()

        res = seasonal_product_performance(
            self.mid,
            timezone.utc,
            source="all",
            group_by="item",
            metric="revenue",
            today=date(2025, 12, 16),
        )
        self.assertTrue(res["has_data"])
        self.assertEqual(res["observed_seasons_count"], 3)
        by_lbl = {r["label"]: r for r in res["rows"]}

        # Even though Summer had 10 market days ($100 total Yarn) vs Winter 2 days ($80 total Yarn),
        # normalized Winter velocity is $40/day vs Summer $10/day -> MUST be Winter Peak!
        yarn_row = by_lbl["Alpaca Yarn"]
        self.assertEqual(yarn_row["peak_season"], "winter")
        self.assertEqual(yarn_row["badge_kind"], "peak")
        self.assertIn("Winter Peak", yarn_row["badge_text"])
        self.assertEqual(yarn_row["peak_month_label"], "Dec")

        # Eggs sell $10/day steadily across all 3 seasons -> Year-round staple!
        eggs_row = by_lbl["Farm Eggs"]
        self.assertEqual(eggs_row["badge_kind"], "staple")
        self.assertEqual(eggs_row["badge_text"], "Year-round staple")

        # Honey is Fall Peak with peak month Nov
        honey_row = by_lbl["Fall Honey"]
        self.assertEqual(honey_row["peak_season"], "fall")
        self.assertEqual(honey_row["peak_month_label"], "Nov")

        # Homestead Turkey aggregated across 2024 + 2025 batches cleanly ($225 + $135 = $360)
        turkey_row = by_lbl["Homestead · Turkey"]
        self.assertEqual(turkey_row["total_rev_cents"], 36000)
        self.assertEqual(turkey_row["peak_season"], "fall")

        # Source filtering works strictly
        pos_only = seasonal_product_performance(self.mid, timezone.utc, source="pos")
        self.assertNotIn("Homestead · Turkey", {r["label"] for r in pos_only["rows"]})
        hs_only = seasonal_product_performance(self.mid, timezone.utc, source="homestead")
        self.assertEqual({r["label"] for r in hs_only["rows"]}, {"Homestead · Turkey"})

        # Category grouping works
        cats = seasonal_product_performance(self.mid, timezone.utc, group_by="category")
        cat_labels = {r["label"] for r in cats["rows"]}
        self.assertTrue({"Eggs", "Fiber", "Pantry", "Homestead Pickups & Live"}.issubset(cat_labels))

        # Marketplace filter restricts dates strictly to tagged market days
        mp_res = seasonal_product_performance(self.mid, timezone.utc, marketplace_id=mp_id, source="pos")
        mp_by_lbl = {r["label"]: r for r in mp_res["rows"]}
        # Honey sold on 2025-11-20 (tagged) -> $30; 2025-11-10 excluded
        self.assertEqual(mp_by_lbl["Fall Honey"]["total_rev_cents"], 3000)

        # Single-season baseline check
        summer_only = seasonal_product_performance(self.mid, timezone.utc, source="pos")
        # Already multi-season above; test fresh merchant with 1 season below in dedicated assertions

        # pack_list season_months averages ONLY across Winter months (Dec: 2 Winter days -> 2 Yarn/day * 1.25 = 3 units)
        pack_winter = suggest_pack_list(
            self.mid,
            "2020-01-01T00:00:00",
            "2026-12-31T23:59:59",
            timezone.utc,
            season_months=(12, 1, 2),
        )
        self.assertEqual(pack_winter["days"], 2)
        pack_map = {it["name"]: it for it in pack_winter["items"]}
        self.assertEqual(pack_map["Alpaca Yarn"]["avg_per_day"], 2.0)
        self.assertNotIn("Fall Honey", pack_map)

    def test_untracked_negative_stock_merchant_zach_scenario(self):
        # Zach never enters opening stock (initial_qty=None), sells 15 jars -> ledger sum is -15.
        # Positive sales MUST still power Top Products, Summary, Pack List, & Seasonal Insights,
        # without false "Sold out" flags or false "Short X" / 1.5x scarcity buffers!
        untracked_honey = self._add_sku("Zach Wildflower Honey", 1400, category="Honey", initial_qty=None)
        tracked_zero_jam = self._add_sku("Tracked Berry Jam", 900, category="Jam", initial_qty=2)

        for i in range(15):
            record_cash_sale(
                self.mid,
                f"zach-sale-{i}",
                [{"sku_id": untracked_honey, "quantity": 1}],
                occurred_at=f"2026-07-{(i % 5) + 1:02d}T12:00:00",
                created_by=self.uid,
            )
        # Deplete tracked_zero_jam to 0 so tracked sellout still works
        record_cash_sale(
            self.mid,
            "jam-sellout",
            [{"sku_id": tracked_zero_jam, "quantity": 2}],
            occurred_at="2026-07-05T12:00:00",
            created_by=self.uid,
        )

        # Verify on-hand ledger for Zach's honey really is -15
        conn = get_connection()
        try:
            qty_sum = conn.execute(
                "SELECT COALESCE(SUM(delta), 0) FROM stock_ledger WHERE sku_id = ?",
                (untracked_honey,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(qty_sum, -15)

        since, until = "2026-07-01T00:00:00", "2026-07-10T00:00:00"
        summary = sales_summary(self.mid, since, until)
        self.assertEqual(summary["total_cents"], 15 * 1400 + 2 * 900)
        self.assertEqual(summary["units"], 17)

        ins = market_insights(self.mid, since, until)
        top_names = [p["name"] for p in ins["top_by_units"]]
        self.assertIn("Zach Wildflower Honey", top_names)
        sellout_names = [s["name"] for s in ins["sellouts"]]
        self.assertNotIn("Zach Wildflower Honey", sellout_names)
        self.assertIn("Tracked Berry Jam", sellout_names)

        pack = suggest_pack_list(self.mid, since, until, timezone.utc)
        by_name = {it["name"]: it for it in pack["items"]}
        honey_pack = by_name["Zach Wildflower Honey"]
        self.assertFalse(honey_pack["stock_tracked"])
        self.assertIsNone(honey_pack["on_hand"])
        self.assertFalse(honey_pack["sold_out"])
        self.assertEqual(honey_pack["short_by"], 0)
        # 15 units / 5 days = 3.0/day -> normal 1.25x = 4 (NOT 1.5x = 5!)
        self.assertEqual(honey_pack["pack_qty"], 4)

        jam_pack = by_name["Tracked Berry Jam"]
        self.assertTrue(jam_pack["stock_tracked"])
        self.assertTrue(jam_pack["sold_out"])
        self.assertEqual(jam_pack["short_by"], jam_pack["pack_qty"])

        # Single-season data -> Building baseline badge
        seas = seasonal_product_performance(self.mid, timezone.utc, source="pos")
        self.assertEqual(seas["observed_seasons_count"], 1)
        h_row = next(r for r in seas["rows"] if r["label"] == "Zach Wildflower Honey")
        self.assertEqual(h_row["badge_kind"], "baseline")
        self.assertEqual(h_row["total_units"], 15)
        self.assertEqual(h_row["total_rev_cents"], 15 * 1400)

        # HTTP /insights renders 200 across view/source/group/metric/pack_mode toggles with desktop & mobile markup
        for qs in (
            "/insights",
            "/insights?season_view=months&season_metric=units",
            "/insights?season_src=pos&season_group=category&pack_mode=season",
            "/insights?season_src=homestead",
        ):
            resp = self.client.get(qs)
            self.assertEqual(resp.status_code, 200, qs)
            self.assertIn("Seasonal product performance", resp.text, qs)
            if "season_src=homestead" in qs:
                self.assertIn("No completed sales recorded yet", resp.text, qs)
            else:
                self.assertIn('class="resp-cards"', resp.text, qs)
            self.assertNotIn("|safe", resp.text, qs)
        resp_all = self.client.get("/insights?period=all")
        self.assertIn("Untracked", resp_all.text)


if __name__ == "__main__":
    unittest.main()
