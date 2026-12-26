import json
import os
import re
import tempfile
import unittest

from fastapi.testclient import TestClient

from homestead.database import init_db
from inventory.app import app as inventory_app
from inventory.db import get_connection, init_inventory_db
from inventory.merchants import OWNER, add_member
from inventory.shop import (
    build_sku_promo_fields,
    create_public_shop_order_atomic,
    get_public_shop_by_slug,
    save_shop_settings,
)
from inventory.stock import add_ledger_entry
from shared.auth import create_user
from shared.merchants import create_merchant


def _insert_sku(
    merchant_id: int,
    *,
    name: str,
    sku_code: str,
    price_cents: int,
    on_hand: float = 5,
    category: str = "Meat",
    variant_name: str = "",
    sell_mode: str = "unit",
    listed_on_shop: int = 1,
    site_sort_order: int = 0,
    promo_kind: str = "",
    promo_badge: str = "",
    promo_price_cents: int | None = None,
) -> int:
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO skus (
                merchant_id, zettle_product_uuid, zettle_variant_uuid, name, variant_name,
                sku_code, price_cents, active, category, sell_mode, item_type,
                listed_on_shop, site_sort_order, promo_kind, promo_badge, promo_price_cents,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'product', ?, ?, ?, ?, ?, '2026-01-01T00:00:00')
            """,
            (
                merchant_id,
                f"prod-{sku_code}",
                f"var-{sku_code}",
                name,
                variant_name,
                sku_code,
                price_cents,
                category,
                sell_mode,
                listed_on_shop,
                site_sort_order,
                promo_kind,
                promo_badge,
                promo_price_cents,
            ),
        )
        sku_id = int(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()
    if on_hand:
        add_ledger_entry(merchant_id, sku_id, on_hand, "initial", note="Seed stock")
    return sku_id


class ShopDealsAndOrderingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_env = {
            k: os.environ.get(k)
            for k in ("FARM_DB_PATH", "FARM_COOKIE_SECURE", "INVENTORY_COOKIE_SECURE")
        }
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "shop_deals.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        init_db()
        init_inventory_db()

        self.owner = create_user("dealsowner", "secret123", "Deals Owner")
        self.mid = create_merchant("Willow Run Farm")
        add_member(self.mid, int(self.owner["id"]), OWNER)

        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="willow-run",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
        )
        self.anon = TestClient(inventory_app, follow_redirects=False)

    def tearDown(self):
        for k, v in self.prev_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def test_build_sku_promo_fields_rules(self):
        # Hot deal with valid discount and custom badge (trimmed to 32 chars)
        long_badge = "  " + ("X" * 40) + "  "
        hd = build_sku_promo_fields(1200, "hot_deal", long_badge, 900)
        self.assertEqual(hd["promo_kind"], "hot_deal")
        self.assertEqual(len(hd["promo_badge"]), 32)
        self.assertEqual(hd["promo_badge_display"], "X" * 32)
        self.assertEqual(hd["promo_price_cents"], 900)
        self.assertEqual(hd["promo_price_dollars"], 9.0)
        self.assertEqual(hd["effective_price_cents"], 900)
        self.assertEqual(hd["effective_price_dollars"], 9.0)
        self.assertTrue(hd["has_deal_price"])
        self.assertEqual(hd["discount_pct"], 25)

        # Default badge fallbacks
        hd_default = build_sku_promo_fields(1000, "hot_deal", "", 750)
        self.assertEqual(hd_default["promo_badge_display"], "Hot Deal")
        self.assertEqual(hd_default["discount_pct"], 25)

        feat_default = build_sku_promo_fields(1000, "featured", "", None)
        self.assertEqual(feat_default["promo_badge_display"], "Featured")
        self.assertEqual(feat_default["effective_price_cents"], 1000)
        self.assertFalse(feat_default["has_deal_price"])
        self.assertEqual(feat_default["discount_pct"], 0)

        # Unpromoted or invalid kind ignores promo_price_cents and shows no badge
        none_promo = build_sku_promo_fields(1000, "", "Ignored", 500)
        self.assertEqual(none_promo["promo_kind"], "")
        self.assertEqual(none_promo["promo_badge_display"], "")
        self.assertEqual(none_promo["effective_price_cents"], 1000)
        self.assertFalse(none_promo["has_deal_price"])
        self.assertEqual(none_promo["discount_pct"], 0)

        # promo_price_cents >= price_cents or < 0 falls back to price_cents
        eq_price = build_sku_promo_fields(1000, "hot_deal", "Sale", 1000)
        self.assertEqual(eq_price["effective_price_cents"], 1000)
        self.assertFalse(eq_price["has_deal_price"])
        self.assertEqual(eq_price["discount_pct"], 0)

        higher_price = build_sku_promo_fields(1000, "hot_deal", "Sale", 1200)
        self.assertEqual(higher_price["effective_price_cents"], 1000)
        self.assertFalse(higher_price["has_deal_price"])

        neg_price = build_sku_promo_fields(1000, "hot_deal", "Sale", -50)
        self.assertEqual(neg_price["effective_price_cents"], 1000)
        self.assertFalse(neg_price["has_deal_price"])

        # Free promo ($0) is valid when regular price > 0
        free_promo = build_sku_promo_fields(800, "hot_deal", "Free Sample", 0)
        self.assertEqual(free_promo["effective_price_cents"], 0)
        self.assertTrue(free_promo["has_deal_price"])
        self.assertEqual(free_promo["discount_pct"], 100)

    def test_custom_site_sort_order_and_alphabetical_fallback(self):
        # Unordered items (site_sort_order=0) should appear after ordered items,
        # sorted by (category, name, variant_name).
        _insert_sku(
            self.mid,
            name="Zebra Honey",
            sku_code="HON-Z",
            price_cents=1200,
            category="Pantry",
            site_sort_order=1,
        )
        _insert_sku(
            self.mid,
            name="Maple Syrup",
            sku_code="SYR-M",
            price_cents=1500,
            category="Pantry",
            site_sort_order=2,
        )
        _insert_sku(
            self.mid,
            name="Brown Eggs",
            sku_code="EGG-B",
            price_cents=600,
            category="Eggs",
            site_sort_order=0,
        )
        _insert_sku(
            self.mid,
            name="Apple Butter",
            sku_code="BUT-A",
            price_cents=900,
            category="Pantry",
            site_sort_order=0,
        )
        _insert_sku(
            self.mid,
            name="Duck Eggs",
            sku_code="EGG-D",
            price_cents=800,
            category="Eggs",
            site_sort_order=0,
        )

        shop = get_public_shop_by_slug("willow-run")
        self.assertIsNotNone(shop)
        ordered_names = [p["name"] for p in shop["products"]]
        self.assertEqual(
            ordered_names,
            ["Zebra Honey", "Maple Syrup", "Brown Eggs", "Duck Eggs", "Apple Butter"],
        )
        self.assertEqual([p["site_sort_order"] for p in shop["products"]], [1, 2, 0, 0, 0])
        self.assertFalse(shop["has_hot_deals"])
        self.assertFalse(shop["has_featured"])

        resp = self.anon.get("/shop/willow-run")
        self.assertEqual(resp.status_code, 200)
        html = resp.text
        positions = [html.index(f">{nm}</span>") for nm in ordered_names]
        self.assertEqual(positions, sorted(positions))
        # No hot deals -> Hot Deals chip should not render
        self.assertNotIn('data-promo-filter="hot_deal"', html)

    def test_featured_and_hot_deal_rendering_and_filter_chip(self):
        deal_id = _insert_sku(
            self.mid,
            name="Pasture Chicken Wings",
            sku_code="CHK-WNG",
            price_cents=1600,
            category="Meat",
            site_sort_order=1,
            promo_kind="hot_deal",
            promo_badge="Freezer Clearance",
            promo_price_cents=1200,
        )
        feat_id = _insert_sku(
            self.mid,
            name="Raw Clover Honey",
            sku_code="HON-CLV",
            price_cents=1400,
            category="Pantry",
            site_sort_order=2,
            promo_kind="featured",
            promo_badge="",
            promo_price_cents=None,
        )
        reg_id = _insert_sku(
            self.mid,
            name="Dozen Eggs",
            sku_code="EGG-12",
            price_cents=650,
            category="Eggs",
            site_sort_order=3,
        )

        shop = get_public_shop_by_slug("willow-run")
        self.assertTrue(shop["has_hot_deals"])
        self.assertTrue(shop["has_featured"])
        by_id = {p["id"]: p for p in shop["products"]}

        self.assertEqual(by_id[deal_id]["promo_badge_display"], "Freezer Clearance")
        self.assertEqual(by_id[deal_id]["effective_price_cents"], 1200)
        self.assertEqual(by_id[deal_id]["effective_price_dollars"], 12.0)
        self.assertTrue(by_id[deal_id]["has_deal_price"])
        self.assertEqual(by_id[deal_id]["discount_pct"], 25)

        self.assertEqual(by_id[feat_id]["promo_badge_display"], "Featured")
        self.assertEqual(by_id[feat_id]["effective_price_cents"], 1400)
        self.assertFalse(by_id[feat_id]["has_deal_price"])

        self.assertEqual(by_id[reg_id]["promo_badge_display"], "")
        self.assertEqual(by_id[reg_id]["effective_price_cents"], 650)

        resp = self.anon.get("/shop/willow-run")
        self.assertEqual(resp.status_code, 200)
        html = resp.text

        # Hot Deals chip present alongside category chips
        self.assertIn('data-promo-filter="hot_deal"', html)
        self.assertIn(">Hot Deals</button>", html)

        # Card classes and data-promo attributes
        self.assertIn(
            f'class="card shop-prod is-hot-deal" data-sku-id="{deal_id}" data-cat="Meat" data-promo="hot_deal"',
            html,
        )
        self.assertIn(
            f'class="card shop-prod is-featured" data-sku-id="{feat_id}" data-cat="Pantry" data-promo="featured"',
            html,
        )
        self.assertIn(
            f'class="card shop-prod" data-sku-id="{reg_id}" data-cat="Eggs" data-promo=""',
            html,
        )

        # Badges, savings percentage, strikethrough original price, bold deal price
        self.assertIn('<span class="pill red">Freezer Clearance · -25%</span>', html)
        self.assertIn('<span class="pill blue">Featured</span>', html)
        self.assertIn('<s class="fsite-price-strike">$16.00</s>', html)
        self.assertIn('<strong class="fsite-deal-price">$12.00</strong>', html)

        # Embedded JSON for client cart contains effective_price_cents and JS reads it
        m = re.search(
            r'<script id="shop-products-init" type="application/json">(.*?)</script>',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m)
        embedded = json.loads(m.group(1))
        embedded_by_id = {p["id"]: p for p in embedded}
        self.assertEqual(embedded_by_id[deal_id]["effective_price_cents"], 1200)
        self.assertIn("p.effective_price_cents", html)

    def test_hot_deals_chip_renders_even_with_single_category(self):
        _insert_sku(
            self.mid,
            name="Ground Beef",
            sku_code="BEEF-1",
            price_cents=1000,
            category="Meat",
            promo_kind="hot_deal",
            promo_price_cents=800,
        )
        _insert_sku(
            self.mid,
            name="Ribeye Steak",
            sku_code="BEEF-2",
            price_cents=2200,
            category="Meat",
        )
        resp = self.anon.get("/shop/willow-run")
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="shop-cats"', resp.text)
        self.assertIn('data-promo-filter="hot_deal"', resp.text)

    def test_create_shop_order_charges_effective_deal_price_and_preserves_regular_price(self):
        deal_sku = _insert_sku(
            self.mid,
            name="Smoked Bacon",
            sku_code="PRK-BAC",
            price_cents=1500,
            on_hand=10,
            promo_kind="hot_deal",
            promo_badge="Weekend Deal",
            promo_price_cents=1100,
        )
        unpromoted_with_stale_promo = _insert_sku(
            self.mid,
            name="Pork Sausage",
            sku_code="PRK-SAU",
            price_cents=1000,
            on_hand=10,
            promo_kind="",
            promo_badge="Old Badge",
            promo_price_cents=700,
        )
        overpriced_promo = _insert_sku(
            self.mid,
            name="Pork Chops",
            sku_code="PRK-CHP",
            price_cents=1200,
            on_hand=10,
            promo_kind="hot_deal",
            promo_badge="Promo",
            promo_price_cents=1200,
        )
        higher_promo = _insert_sku(
            self.mid,
            name="Ham Steak",
            sku_code="PRK-HAM",
            price_cents=1300,
            on_hand=10,
            promo_kind="featured",
            promo_badge="Chef Pick",
            promo_price_cents=1500,
        )

        # Direct atomic order call
        order = create_public_shop_order_atomic(
            "willow-run",
            customer_name="Jane Shopper",
            customer_phone="555-234-5678",
            fulfillment_type="porch",
            payment_method="cash",
            items=[
                {"sku_id": deal_sku, "quantity": 2},
                {"sku_id": unpromoted_with_stale_promo, "quantity": 1},
                {"sku_id": overpriced_promo, "quantity": 1},
                {"sku_id": higher_promo, "quantity": 1},
            ],
        )
        items_by_sku = {it["sku_id"]: it for it in order["items"]}
        # Hot deal charged at $11.00 x 2 = $22.00
        self.assertEqual(items_by_sku[deal_sku]["unit_price_cents"], 1100)
        self.assertEqual(items_by_sku[deal_sku]["subtotal_cents"], 2200)
        # promo_kind == '' falls back to $10.00
        self.assertEqual(items_by_sku[unpromoted_with_stale_promo]["unit_price_cents"], 1000)
        self.assertEqual(items_by_sku[unpromoted_with_stale_promo]["subtotal_cents"], 1000)
        # promo_price_cents == price_cents falls back to $12.00
        self.assertEqual(items_by_sku[overpriced_promo]["unit_price_cents"], 1200)
        # promo_price_cents > price_cents falls back to $13.00
        self.assertEqual(items_by_sku[higher_promo]["unit_price_cents"], 1300)

        expected_total = 2200 + 1000 + 1200 + 1300
        self.assertEqual(order["total_cents"], expected_total)
        self.assertEqual(order["total_dollars"], round(expected_total / 100.0, 2))

        # Verify skus.price_cents was NEVER altered in DB
        conn = get_connection()
        try:
            row = conn.execute(
                "SELECT price_cents, promo_price_cents FROM skus WHERE id = ?",
                (deal_sku,),
            ).fetchone()
            self.assertEqual(int(row["price_cents"]), 1500)
            self.assertEqual(int(row["promo_price_cents"]), 1100)
        finally:
            conn.close()

        # Verify HTTP checkout endpoint returns the same deal pricing
        r_api = self.anon.post(
            "/api/shop/willow-run/order",
            json={
                "customer_name": "Sam Buyer",
                "customer_email": "sam@example.com",
                "fulfillment_type": "porch",
                "payment_method": "venmo",
                "items": [{"sku_id": deal_sku, "quantity": 1}],
            },
        )
        self.assertEqual(r_api.status_code, 200)
        data = r_api.json()
        self.assertEqual(data["total_cents"], 1100)
        self.assertEqual(data["items"][0]["unit_price_cents"], 1100)


if __name__ == "__main__":
    unittest.main()
