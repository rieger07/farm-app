import csv
import io
import os
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from fastapi.testclient import TestClient

from app import app as homestead_app
from homestead.database import init_db
from homestead.db.batches import (
    add_batch_feed_log,
    add_batch_harvest,
    add_batch_sale,
    save_batch,
)
from homestead.db.customers import save_customer
from homestead.db.expenses import add_farm_expense
from homestead.db.shares import (
    create_harvest_with_shares,
    list_batch_harvest_shares,
    update_share_assignment,
)
from homestead.tax_books import build_unified_tax_books
from inventory.app import app as inventory_app
from inventory.cogs import create_consumable, record_consumable_purchase
from inventory.db import get_connection, init_inventory_db
from inventory.marketplaces import save_market_day, save_marketplace
from inventory.merchants import MANAGER, OWNER, STAFF, add_member
from inventory.shop import (
    cancel_shop_order,
    complete_shop_order,
    get_public_shop_by_slug,
    save_shop_settings,
)
from inventory.stock import (
    add_ledger_entry,
    bulk_set_shop_listing,
    list_stock,
    set_item_type,
    set_shop_listing,
)
from shared.auth import create_user
from shared.merchants import create_merchant


def _insert_sku(
    merchant_id: int,
    *,
    name: str,
    sku_code: str,
    price_cents: int,
    on_hand: float = 0,
    category: str = "Meat",
    sell_mode: str = "unit",
    item_type: str = "product",
    listed_on_shop: int = 0,
) -> int:
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO skus (
                merchant_id, zettle_product_uuid, zettle_variant_uuid, name, variant_name,
                sku_code, price_cents, active, category, sell_mode, item_type,
                listed_on_shop, updated_at
            ) VALUES (?, ?, ?, ?, '', ?, ?, 1, ?, ?, ?, ?, '2026-01-01T00:00:00')
            """,
            (
                merchant_id,
                f"prod-{sku_code}",
                f"var-{sku_code}",
                name,
                sku_code,
                price_cents,
                category,
                sell_mode,
                item_type,
                listed_on_shop,
            ),
        )
        sku_id = int(cur.lastrowid)
        conn.commit()
    finally:
        conn.close()
    if on_hand:
        add_ledger_entry(merchant_id, sku_id, on_hand, "initial", note="Initial seed")
    return sku_id


def _on_hand_for(merchant_id: int, sku_id: int) -> float:
    for row in list_stock(merchant_id, include_fees=True):
        if int(row["id"]) == int(sku_id):
            return float(row["on_hand"])
    raise AssertionError(f"SKU {sku_id} not found")


class ShopStorefrontTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = os.environ.get("FARM_DB_PATH")
        self.prev_hs_sec = os.environ.get("FARM_COOKIE_SECURE")
        self.prev_il_sec = os.environ.get("INVENTORY_COOKIE_SECURE")
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "shop.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        init_db()
        init_inventory_db()

        self.owner = create_user("owner1", "secret123", "Owner One")
        self.owner_id = int(self.owner["id"])
        self.mid = create_merchant("Maple Farm")
        add_member(self.mid, self.owner_id, OWNER)

        self.other = create_user("owner2", "secret123", "Owner Two")
        self.other_mid = create_merchant("Oak Farm")
        add_member(self.other_mid, int(self.other["id"]), OWNER)

        self.staff = create_user("staff1", "secret123", "Staff One")
        add_member(self.mid, int(self.staff["id"]), STAFF)

        self.eggs_id = _insert_sku(
            self.mid,
            name="Farm Eggs",
            sku_code="EGG-DZ",
            price_cents=600,
            on_hand=5,
            category="Eggs",
            listed_on_shop=1,
        )
        self.honey_id = _insert_sku(
            self.mid,
            name="Wildflower Honey",
            sku_code="HON-16",
            price_cents=1400,
            on_hand=3,
            category="Pantry",
            listed_on_shop=0,
        )
        self.fee_id = _insert_sku(
            self.mid,
            name="Card Processing Fee",
            sku_code="FEE-CARD",
            price_cents=100,
            on_hand=10,
            category="Fees",
            item_type="fee",
            listed_on_shop=1,
        )

        self.owner_il = TestClient(inventory_app, follow_redirects=False)
        self.assertEqual(
            self.owner_il.post("/login", data={"username": "owner1", "password": "secret123"}).status_code,
            303,
        )
        self.staff_il = TestClient(inventory_app, follow_redirects=False)
        self.assertEqual(
            self.staff_il.post("/login", data={"username": "staff1", "password": "secret123"}).status_code,
            303,
        )
        self.anon_il = TestClient(inventory_app, follow_redirects=False)

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("FARM_DB_PATH", None)
        else:
            os.environ["FARM_DB_PATH"] = self.prev_db
        if self.prev_hs_sec is None:
            os.environ.pop("FARM_COOKIE_SECURE", None)
        else:
            os.environ["FARM_COOKIE_SECURE"] = self.prev_hs_sec
        if self.prev_il_sec is None:
            os.environ.pop("INVENTORY_COOKIE_SECURE", None)
        else:
            os.environ["INVENTORY_COOKIE_SECURE"] = self.prev_il_sec
        self.tmp.cleanup()

    def test_shop_settings_slug_validation_and_listings(self):
        # Reject demo- prefix outside demo mode
        with self.assertRaises(ValueError):
            save_shop_settings(self.mid, shop_enabled=True, shop_slug="demo-fake-farm")

        # Reject enabling with neither porch nor market hold enabled
        with self.assertRaises(ValueError):
            save_shop_settings(
                self.mid,
                shop_enabled=True,
                shop_slug="maple-stand",
                shop_porch_enabled=False,
                shop_market_hold_enabled=False,
            )

        # Save valid shop settings
        cfg = save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="maple-stand",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
            shop_pickup_instructions="Cooler by the red barn door.",
        )
        self.assertTrue(cfg["shop_enabled"])
        self.assertEqual(cfg["shop_slug"], "maple-stand")

        # Reject duplicate slug on another merchant
        with self.assertRaises(ValueError):
            save_shop_settings(self.other_mid, shop_enabled=True, shop_slug="maple-stand")

        # Public shop omits unlisted SKUs and fee SKUs even if fee row had listed_on_shop=1
        shop = get_public_shop_by_slug("maple-stand")
        self.assertIsNotNone(shop)
        names = [p["name"] for p in shop["products"]]
        self.assertEqual(names, ["Farm Eggs"])

        r_pub = self.anon_il.get("/shop/maple-stand")
        self.assertEqual(r_pub.status_code, 200)
        self.assertIn("Farm Eggs", r_pub.text)
        self.assertNotIn("Wildflower Honey", r_pub.text)
        self.assertNotIn("Card Processing Fee", r_pub.text)

        # Individual toggle via helper / route
        set_shop_listing(self.mid, self.honey_id, True)
        self.assertEqual(
            {p["name"] for p in get_public_shop_by_slug("maple-stand")["products"]},
            {"Farm Eggs", "Wildflower Honey"},
        )

        # Bulk toggle via /farm-stand/listings keeps only selected non-fee SKUs
        r_bulk = self.owner_il.post(
            "/farm-stand/listings",
            data={"listed_sku_ids": [str(self.honey_id)]},
        )
        self.assertEqual(r_bulk.status_code, 303)
        self.assertEqual(
            [p["name"] for p in get_public_shop_by_slug("maple-stand")["products"]],
            ["Wildflower Honey"],
        )

        # Individual toggle back on via bulk_set_shop_listing
        bulk_set_shop_listing(self.mid, [self.eggs_id, self.honey_id, self.fee_id])
        self.assertEqual(
            {p["name"] for p in get_public_shop_by_slug("maple-stand")["products"]},
            {"Farm Eggs", "Wildflower Honey"},
        )
        # Ensure fee SKU stays unlisted or excluded
        set_item_type(self.mid, self.fee_id, "fee")
        self.assertNotIn(
            "Card Processing Fee",
            [p["name"] for p in get_public_shop_by_slug("maple-stand")["products"]],
        )

    def test_atomic_order_hold_pack_complete_cancel_and_ntfy(self):
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="maple-stand",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
            shop_pickup_instructions="Side porch cooler",
        )
        set_shop_listing(self.mid, self.honey_id, True)

        # Disabled fulfillment type rejected
        r_bad_ful = self.anon_il.post(
            "/api/shop/maple-stand/order",
            json={
                "customer_name": "Jordan Lee",
                "customer_phone": "555-0101",
                "fulfillment_type": "market",
                "payment_method": "venmo",
                "items": [{"sku_id": self.eggs_id, "quantity": 1}],
            },
        )
        self.assertIn(r_bad_ful.status_code, (400, 409))

        # Oversell rejected with HTTP 409 and stock unchanged
        r_over = self.anon_il.post(
            "/api/shop/maple-stand/order",
            json={
                "customer_name": "Oversell Buyer",
                "customer_phone": "555-0102",
                "fulfillment_type": "porch",
                "payment_method": "venmo",
                "items": [{"sku_id": self.eggs_id, "quantity": 99}],
            },
        )
        self.assertEqual(r_over.status_code, 409)
        self.assertEqual(_on_hand_for(self.mid, self.eggs_id), 5.0)

        # Valid order holds stock immediately and triggers ntfy async helper
        with patch("inventory.shop.notify_merchant_ntfy_async") as mock_ntfy:
            r_ok = self.anon_il.post(
                "/api/shop/maple-stand/order",
                json={
                    "customer_name": "Alice Smith",
                    "customer_phone": "555-1234",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [
                        {"sku_id": self.eggs_id, "quantity": 2},
                        {"sku_id": self.honey_id, "quantity": 1},
                    ],
                },
            )
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        data = r_ok.json()
        order1_id = int(data["order_id"])
        self.assertTrue(data["order_code"].startswith("FS-"))
        self.assertEqual(data["total_cents"], 2600)
        mock_ntfy.assert_called_once()

        # Stock decremented immediately on hold
        self.assertEqual(_on_hand_for(self.mid, self.eggs_id), 3.0)
        self.assertEqual(_on_hand_for(self.mid, self.honey_id), 2.0)

        # Staff can view /farm-stand and pack + complete order without double-deducting stock
        self.assertEqual(self.staff_il.get("/farm-stand").status_code, 200)
        r_pack = self.staff_il.post(f"/farm-stand/orders/{order1_id}/pack", data={"packed": "1"})
        self.assertEqual(r_pack.status_code, 303)
        r_done = self.staff_il.post(
            f"/farm-stand/orders/{order1_id}/complete",
            data={"payment_method": "venmo"},
        )
        self.assertEqual(r_done.status_code, 303)

        # Stock MUST NOT be double-deducted after completion!
        self.assertEqual(_on_hand_for(self.mid, self.eggs_id), 3.0)
        self.assertEqual(_on_hand_for(self.mid, self.honey_id), 2.0)

        conn = get_connection()
        try:
            sale = conn.execute(
                "SELECT * FROM sales WHERE merchant_id = ? AND external_id = ?",
                (self.mid, f"shop-order-{order1_id}"),
            ).fetchone()
            self.assertIsNotNone(sale)
            self.assertEqual(int(sale["total_cents"]), 2600)
            self.assertEqual(sale["payment_type"], "venmo")
            ord_row = conn.execute("SELECT status, payment_status, sale_id FROM shop_orders WHERE id = ?", (order1_id,)).fetchone()
            self.assertEqual(ord_row["status"], "completed")
            self.assertEqual(ord_row["payment_status"], "paid")
            self.assertEqual(int(ord_row["sale_id"]), int(sale["id"]))
            # All held ledger entries attached to sale_items (no orphaned NULL sale_item_id holds)
            held_unattached = conn.execute(
                """
                SELECT COUNT(*) FROM shop_order_items oi
                JOIN stock_ledger sl ON sl.id = oi.stock_ledger_id
                WHERE oi.order_id = ? AND sl.sale_item_id IS NULL
                """,
                (order1_id,),
            ).fetchone()[0]
            self.assertEqual(held_unattached, 0)
        finally:
            conn.close()

        # Second order -> cancel restores held stock immediately
        with patch("inventory.shop.notify_merchant_ntfy_async"):
            r_ord2 = self.anon_il.post(
                "/api/shop/maple-stand/order",
                json={
                    "customer_name": "Bob Jones",
                    "customer_phone": "555-0199",
                    "fulfillment_type": "porch",
                    "payment_method": "cash",
                    "items": [{"sku_id": self.eggs_id, "quantity": 2}],
                },
            )
        self.assertEqual(r_ord2.status_code, 200)
        order2_id = int(r_ord2.json()["order_id"])
        self.assertEqual(_on_hand_for(self.mid, self.eggs_id), 1.0)

        r_cancel = self.staff_il.post(f"/farm-stand/orders/{order2_id}/cancel")
        self.assertEqual(r_cancel.status_code, 303)
        self.assertEqual(_on_hand_for(self.mid, self.eggs_id), 3.0)

        conn = get_connection()
        try:
            ord2 = conn.execute("SELECT status FROM shop_orders WHERE id = ?", (order2_id,)).fetchone()
            self.assertEqual(ord2["status"], "cancelled")
        finally:
            conn.close()

        # Cannot cancel an already completed order
        with self.assertRaises(ValueError):
            cancel_shop_order(self.mid, order1_id)

        # Staff cannot modify storefront settings or bulk listings
        r_set_staff = self.staff_il.post(
            "/farm-stand/settings",
            data={"shop_enabled": "1", "shop_slug": "hacked-slug"},
        )
        self.assertIn(r_set_staff.status_code, (303, 403))
        r_list_staff = self.staff_il.post(
            "/farm-stand/listings",
            data={"listed_sku_ids": [str(self.eggs_id)]},
        )
        self.assertIn(r_list_staff.status_code, (303, 403))
        # Slug remains unchanged
        self.assertIsNotNone(get_public_shop_by_slug("maple-stand"))
        self.assertIsNone(get_public_shop_by_slug("hacked-slug"))

    def test_shop_security_gates_hold_cap_and_auto_expiry(self):
        # Bump eggs stock so multiple holds can coexist
        add_ledger_entry(self.mid, self.eggs_id, 10, "restock", note="Extra stock for gates test")
        start_eggs = _on_hand_for(self.mid, self.eggs_id)
        self.assertEqual(start_eggs, 15.0)

        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="maple-stand",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
            shop_access_mode="open",
            shop_max_open_holds=2,
            shop_hold_expiry_hours=24,
        )

        # 1. Missing both phone and email -> HTTP 400, stock untouched
        r_no_contact = self.anon_il.post(
            "/api/shop/maple-stand/order",
            headers={"x-forwarded-for": "203.0.113.10"},
            json={
                "customer_name": "No Contact",
                "fulfillment_type": "porch",
                "payment_method": "venmo",
                "items": [{"sku_id": self.eggs_id, "quantity": 1}],
            },
        )
        self.assertEqual(r_no_contact.status_code, 400)
        self.assertEqual(_on_hand_for(self.mid, self.eggs_id), start_eggs)

        # 2. Open-hold cap (max=2): 1st & 2nd succeed, 3rd from same IP or same phone/email -> 429
        with patch("inventory.shop.notify_merchant_ntfy_async"):
            r1 = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.10"},
                json={
                    "customer_name": "Buyer One",
                    "customer_phone": "555-222-1111",
                    "customer_email": "one@example.com",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            r2 = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.10"},
                json={
                    "customer_name": "Buyer One Again",
                    "customer_phone": "555-222-1111",
                    "customer_email": "one@example.com",
                    "fulfillment_type": "porch",
                    "payment_method": "cash",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            self.assertEqual(r1.status_code, 200, r1.text)
            self.assertEqual(r2.status_code, 200, r2.text)
            ord1_id = int(r1.json()["order_id"])
            ord2_id = int(r2.json()["order_id"])
            self.assertEqual(_on_hand_for(self.mid, self.eggs_id), start_eggs - 2)

            # Same IP -> 429
            r3_ip = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.10"},
                json={
                    "customer_name": "Different Person Same IP",
                    "customer_phone": "555-333-9999",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            self.assertEqual(r3_ip.status_code, 429)

            # Different IP but same phone -> 429
            r3_phone = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.20"},
                json={
                    "customer_name": "Same Phone Diff IP",
                    "customer_phone": "(555) 222-1111",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            self.assertEqual(r3_phone.status_code, 429)

            # Different IP but same email -> 429
            r3_email = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.21"},
                json={
                    "customer_name": "Same Email Diff IP",
                    "customer_email": "ONE@EXAMPLE.COM",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            self.assertEqual(r3_email.status_code, 429)
            self.assertEqual(_on_hand_for(self.mid, self.eggs_id), start_eggs - 2)

            # Cancel ord1 -> frees a slot & restores stock
            self.assertEqual(self.staff_il.post(f"/farm-stand/orders/{ord1_id}/cancel").status_code, 303)
            self.assertEqual(_on_hand_for(self.mid, self.eggs_id), start_eggs - 1)

            # New order succeeds now
            r_freed = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.10"},
                json={
                    "customer_name": "Freed Slot Buyer",
                    "customer_phone": "555-222-1111",
                    "fulfillment_type": "porch",
                    "payment_method": "cash",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            self.assertEqual(r_freed.status_code, 200, r_freed.text)
            ord3_id = int(r_freed.json()["order_id"])

            # Complete ord2 -> also frees a slot (paid & completed no longer counts)
            self.assertEqual(
                self.staff_il.post(
                    f"/farm-stand/orders/{ord2_id}/complete",
                    data={"payment_method": "cash"},
                ).status_code,
                303,
            )

        # 3. Auto-expiry: backdate expires_at on held ord3 and a packed order
        with patch("inventory.shop.notify_merchant_ntfy_async"):
            r_packed_ord = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.30"},
                json={
                    "customer_name": "Packed Buyer",
                    "customer_phone": "555-444-0001",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 2}],
                },
            )
        self.assertEqual(r_packed_ord.status_code, 200)
        packed_id = int(r_packed_ord.json()["order_id"])
        self.assertEqual(
            self.staff_il.post(f"/farm-stand/orders/{packed_id}/pack", data={"packed": "1"}).status_code,
            303,
        )
        before_expiry_qty = _on_hand_for(self.mid, self.eggs_id)

        conn = get_connection()
        try:
            conn.execute(
                "UPDATE shop_orders SET expires_at = '2020-01-01T00:00:00' WHERE id IN (?, ?)",
                (ord3_id, packed_id),
            )
            conn.commit()
        finally:
            conn.close()

        # Trigger expiry via get_public_shop_by_slug
        shop = get_public_shop_by_slug("maple-stand")
        self.assertIsNotNone(shop)
        self.assertEqual(_on_hand_for(self.mid, self.eggs_id), before_expiry_qty + 1)

        conn = get_connection()
        try:
            r_o3 = conn.execute(
                "SELECT status, cancel_reason FROM shop_orders WHERE id = ?", (ord3_id,)
            ).fetchone()
            r_pk = conn.execute(
                "SELECT status, cancel_reason FROM shop_orders WHERE id = ?", (packed_id,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(r_o3["status"], "cancelled")
        self.assertEqual(r_o3["cancel_reason"], "expired")
        self.assertEqual(r_pk["status"], "packed")

        # 4. Shared PIN gate
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="maple-stand",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
            shop_access_mode="pin",
            shop_access_pin="PORCH26",
            shop_max_open_holds=5,
            shop_hold_expiry_hours=24,
        )
        r_pin_page = self.anon_il.get("/shop/maple-stand")
        self.assertEqual(r_pin_page.status_code, 200)
        self.assertNotIn("PORCH26", r_pin_page.text)

        # Missing PIN -> 403
        self.assertEqual(
            self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.40"},
                json={
                    "customer_name": "Pin Guest",
                    "customer_phone": "555-666-0001",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            ).status_code,
            403,
        )
        # Wrong PIN -> 403
        self.assertEqual(
            self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.40"},
                json={
                    "customer_name": "Pin Guest",
                    "customer_phone": "555-666-0001",
                    "access_pin": "WRONG",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            ).status_code,
            403,
        )
        # Correct PIN (case-insensitive) -> 200
        with patch("inventory.shop.notify_merchant_ntfy_async"):
            r_pin_ok = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.40"},
                json={
                    "customer_name": "Pin Guest",
                    "customer_phone": "555-666-0001",
                    "access_pin": "porch26",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
        self.assertEqual(r_pin_ok.status_code, 200, r_pin_ok.text)

        # 5. Known Customers Only gate
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="maple-stand",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
            shop_access_mode="known_customers",
            shop_max_open_holds=5,
            shop_hold_expiry_hours=24,
        )
        save_customer(
            self.owner_id,
            name="Regular Pat",
            phone="(555) 777-8899",
            email="pat@farm.test",
        )
        # Unknown phone/email -> 403
        self.assertEqual(
            self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.50"},
                json={
                    "customer_name": "Stranger",
                    "customer_phone": "555-000-0000",
                    "customer_email": "nope@example.com",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            ).status_code,
            403,
        )
        with patch("inventory.shop.notify_merchant_ntfy_async"):
            # Normalized phone match ('15557778899' matches '(555) 777-8899') -> 200
            r_known_phone = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.51"},
                json={
                    "customer_name": "Regular Pat",
                    "customer_phone": "15557778899",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            self.assertEqual(r_known_phone.status_code, 200, r_known_phone.text)
            # Case-insensitive email match -> 200
            r_known_email = self.anon_il.post(
                "/api/shop/maple-stand/order",
                headers={"x-forwarded-for": "203.0.113.52"},
                json={
                    "customer_name": "Regular Pat",
                    "customer_email": "PAT@farm.test",
                    "fulfillment_type": "porch",
                    "payment_method": "cash",
                    "items": [{"sku_id": self.eggs_id, "quantity": 1}],
                },
            )
            self.assertEqual(r_known_email.status_code, 200, r_known_email.text)

    def test_by_weight_unit_stock_pricing_and_hold_quantity(self):
        chicken_id = _insert_sku(
            self.mid,
            name="Whole Chicken",
            sku_code="POULT-CHK",
            price_cents=500,
            on_hand=6,
            category="Poultry",
            sell_mode="lb_stock_unit",
            listed_on_shop=1,
        )
        turkey_id = _insert_sku(
            self.mid,
            name="Whole Turkey",
            sku_code="POULT-TRK",
            price_cents=500,
            on_hand=3,
            category="Poultry",
            sell_mode="lb_stock_unit",
            listed_on_shop=1,
        )
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="poultry-stand",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
        )

        # Public shop metadata and HTML show $/lb and by-weight note
        shop = get_public_shop_by_slug("poultry-stand")
        self.assertIsNotNone(shop)
        by_id = {p["id"]: p for p in shop["products"]}
        self.assertEqual(by_id[chicken_id]["unit_label"], "lb")
        self.assertTrue(by_id[chicken_id]["priced_by_weight"])
        self.assertEqual(by_id[turkey_id]["unit_label"], "lb")
        self.assertTrue(by_id[turkey_id]["priced_by_weight"])

        r_pub = self.anon_il.get("/shop/poultry-stand")
        self.assertEqual(r_pub.status_code, 200)
        self.assertIn("$5.00", r_pub.text)
        self.assertIn("/lb", r_pub.text)
        self.assertIn("Sold per bird by weight · price varies by available stock", r_pub.text)

        # Over-reserving more birds than on hand is rejected (409)
        r_over = self.anon_il.post(
            "/api/shop/poultry-stand/order",
            json={
                "customer_name": "Too Many",
                "customer_phone": "555-222-3333",
                "fulfillment_type": "porch",
                "payment_method": "cash",
                "items": [{"sku_id": turkey_id, "quantity": 4}],
            },
        )
        self.assertEqual(r_over.status_code, 409)

        # Mixed order (fixed eggs + 5 whole chickens): deducts 5 chickens, excludes chicken from fixed total
        with patch("inventory.shop.notify_merchant_ntfy_async"):
            r_mixed = self.anon_il.post(
                "/api/shop/poultry-stand/order",
                headers={"x-forwarded-for": "203.0.113.80"},
                json={
                    "customer_name": "Chris Bird",
                    "customer_phone": "555-444-5555",
                    "fulfillment_type": "porch",
                    "payment_method": "venmo",
                    "items": [
                        {"sku_id": self.eggs_id, "quantity": 2},
                        {"sku_id": chicken_id, "quantity": 5},
                    ],
                },
            )
        self.assertEqual(r_mixed.status_code, 200, r_mixed.text)
        mixed = r_mixed.json()
        self.assertEqual(mixed["total_cents"], 1200)
        self.assertTrue(mixed["has_weight_items"])
        self.assertFalse(mixed["all_weight_items"])
        chicken_line = next(it for it in mixed["items"] if it["sku_id"] == chicken_id)
        self.assertEqual(chicken_line["unit_label"], "lb")
        self.assertTrue(chicken_line["priced_by_weight"])
        self.assertEqual(chicken_line["subtotal_cents"], 0)
        self.assertEqual(chicken_line["quantity"], 5)

        # Verify all 5 whole chickens were deducted from stock_ledger (6 - 5 = 1 left)
        self.assertEqual(_on_hand_for(self.mid, chicken_id), 1.0)

        # Weight-only order
        with patch("inventory.shop.notify_merchant_ntfy_async"):
            r_wt = self.anon_il.post(
                "/api/shop/poultry-stand/order",
                headers={"x-forwarded-for": "203.0.113.81"},
                json={
                    "customer_name": "Pat Turkey",
                    "customer_email": "pat.turkey@example.com",
                    "fulfillment_type": "porch",
                    "payment_method": "cash",
                    "items": [{"sku_id": turkey_id, "quantity": 2}],
                },
            )
        self.assertEqual(r_wt.status_code, 200, r_wt.text)
        wt = r_wt.json()
        self.assertEqual(wt["total_cents"], 0)
        self.assertTrue(wt["has_weight_items"])
        self.assertTrue(wt["all_weight_items"])

        self.assertEqual(_on_hand_for(self.mid, turkey_id), 1.0)

        # Merchant Farm Stand page shows Weigh at pickup badge, By weight line, and TBD total
        r_admin = self.owner_il.get("/farm-stand")
        self.assertEqual(r_admin.status_code, 200)
        self.assertIn("Weigh at pickup", r_admin.text)
        self.assertIn("By weight", r_admin.text)
        self.assertIn("+ wt", r_admin.text)
        self.assertIn("TBD", r_admin.text)

    def test_sku_photo_upload_visibility_and_delete(self):
        # Minimal valid 1x1 PNG
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        # Reject non-image payload
        r_bad = self.owner_il.post(
            "/inventory/stock",
            data={
                "sku_id": str(self.honey_id),
                "low_stock_threshold": "5",
                "sell_mode": "unit",
            },
            files={"photo_file": ("bad.txt", b"not an image", "text/plain")},
        )
        self.assertEqual(r_bad.status_code, 303)
        self.assertIn("Unsupported+image+format", r_bad.headers.get("location", ""))

        # Upload valid PNG to unlisted SKU (self.honey_id)
        r_up = self.owner_il.post(
            "/inventory/stock",
            data={
                "sku_id": str(self.honey_id),
                "low_stock_threshold": "5",
                "sell_mode": "unit",
            },
            files={"photo_file": ("honey.png", png_bytes, "image/png")},
        )
        self.assertEqual(r_up.status_code, 303)
        self.assertNotIn("Error", r_up.headers.get("location", ""))

        honey_row = next(r for r in list_stock(self.mid) if r["id"] == self.honey_id)
        self.assertTrue(honey_row["photo_version"])

        # Owner sees photo (private cache since unlisted, server-encoded WebP/JPEG)
        r_owner = self.owner_il.get(f"/sku-photo/{self.honey_id}?v={honey_row['photo_version']}")
        self.assertEqual(r_owner.status_code, 200)
        self.assertIn(r_owner.headers.get("content-type"), ("image/webp", "image/jpeg"))
        self.assertIn("private", r_owner.headers.get("cache-control", ""))
        self.assertEqual(r_owner.headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(r_owner.headers.get("content-security-policy"), "default-src 'none'")

        # Anonymous user cannot view unlisted SKU photo
        r_anon_hidden = self.anon_il.get(f"/sku-photo/{self.honey_id}")
        self.assertEqual(r_anon_hidden.status_code, 404)

        # Other workspace cannot view unlisted SKU photo
        other_il = TestClient(inventory_app, follow_redirects=False)
        self.assertEqual(
            other_il.post("/login", data={"username": "owner2", "password": "secret123"}).status_code,
            303,
        )
        self.assertEqual(other_il.get(f"/sku-photo/{self.honey_id}").status_code, 404)

        # List on enabled shop -> public photo works & thumbnails render
        save_shop_settings(
            self.mid,
            shop_enabled=True,
            shop_slug="photo-stand",
            shop_porch_enabled=True,
            shop_market_hold_enabled=False,
        )
        r_pub_upload = self.owner_il.post(
            "/inventory/stock",
            data={
                "sku_id": str(self.eggs_id),
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "shop_listing_present": "1",
                "listed_on_shop": "1",
            },
            files={"photo_file": ("eggs.png", png_bytes, "image/png")},
        )
        self.assertEqual(r_pub_upload.status_code, 303)
        eggs_row = next(r for r in list_stock(self.mid) if r["id"] == self.eggs_id)
        r_anon_pub = self.anon_il.get(f"/sku-photo/{self.eggs_id}?v={eggs_row['photo_version']}")
        self.assertEqual(r_anon_pub.status_code, 200)
        self.assertIn("public", r_anon_pub.headers.get("cache-control", ""))

        self.assertIn(f"/sku-photo/{self.eggs_id}?v={eggs_row['photo_version']}", self.owner_il.get("/inventory").text)
        self.assertIn(f"/sku-photo/{self.eggs_id}?v={eggs_row['photo_version']}", self.owner_il.get("/farm-stand").text)
        self.assertIn(f"/sku-photo/{self.eggs_id}?v={eggs_row['photo_version']}", self.anon_il.get("/shop/photo-stand").text)

        # Remove photo
        r_rm = self.owner_il.post(
            "/inventory/stock",
            data={
                "sku_id": str(self.eggs_id),
                "low_stock_threshold": "5",
                "sell_mode": "unit",
                "remove_photo": "1",
            },
        )
        self.assertEqual(r_rm.status_code, 303)
        eggs_after = next(r for r in list_stock(self.mid) if r["id"] == self.eggs_id)
        self.assertEqual(eggs_after["photo_version"], "")
        self.assertEqual(self.owner_il.get(f"/sku-photo/{self.eggs_id}").status_code, 404)

    def test_farm_stand_listing_search_and_category_filter(self):
        # Add an uncategorized product to verify the Uncategorized option appears
        _insert_sku(
            self.mid,
            name="Porch Tote Bag",
            sku_code="TOTE-1",
            price_cents=1200,
            on_hand=4,
            category="",
            listed_on_shop=0,
        )
        r = self.owner_il.get("/farm-stand")
        self.assertEqual(r.status_code, 200)
        html = r.text
        self.assertIn('id="fs-listing-search"', html)
        self.assertIn('id="fs-listing-cat"', html)
        self.assertIn('id="fs-listing-only"', html)
        self.assertIn('id="fs-listing-count"', html)
        self.assertIn('<option value="Eggs">Eggs</option>', html)
        self.assertIn('<option value="Pantry">Pantry</option>', html)
        self.assertIn('<option value="__uncategorized__">Uncategorized</option>', html)
        # Fee items and their categories must be excluded from listing setup filters
        self.assertNotIn('<option value="Fees">Fees</option>', html)
        # Listing items carry lowercase search text (incl. SKU code & category) and category
        self.assertIn('data-cat="Eggs"', html)
        self.assertIn('data-cat="Pantry"', html)
        self.assertIn('data-cat=""', html)
        self.assertIn('data-text="farm eggs  egg-dz eggs"', html)
        self.assertIn('data-text="wildflower honey  hon-16 pantry"', html)
        self.assertIn('data-text="porch tote bag  tote-1 "', html)
        # Filter-aware Select/Clear buttons and empty state are present
        self.assertIn('id="fs-select-all-btn"', html)
        self.assertIn('id="fs-clear-all-btn"', html)
        self.assertIn('id="fs-listing-empty"', html)


class UnifiedTaxPacketTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = os.environ.get("FARM_DB_PATH")
        self.prev_hs_sec = os.environ.get("FARM_COOKIE_SECURE")
        self.prev_il_sec = os.environ.get("INVENTORY_COOKIE_SECURE")
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "tax.db")
        os.environ["FARM_COOKIE_SECURE"] = "0"
        os.environ["INVENTORY_COOKIE_SECURE"] = "0"
        init_db()
        init_inventory_db()

        self.owner = create_user("farmer", "secret123", "Farm Owner")
        self.uid = int(self.owner["id"])
        self.mid = create_merchant("Pine Ridge Farm")
        add_member(self.mid, self.uid, OWNER)

        self.staff = create_user("helper", "secret123", "Farm Helper")
        add_member(self.mid, int(self.staff["id"]), STAFF)

        self.owner_hs = TestClient(homestead_app, follow_redirects=False)
        self.assertEqual(
            self.owner_hs.post("/login", data={"username": "farmer", "password": "secret123"}).status_code,
            303,
        )
        self.staff_hs = TestClient(homestead_app, follow_redirects=False)
        self.assertEqual(
            self.staff_hs.post("/login", data={"username": "helper", "password": "secret123"}).status_code,
            303,
        )

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("FARM_DB_PATH", None)
        else:
            os.environ["FARM_DB_PATH"] = self.prev_db
        if self.prev_hs_sec is None:
            os.environ.pop("FARM_COOKIE_SECURE", None)
        else:
            os.environ["FARM_COOKIE_SECURE"] = self.prev_hs_sec
        if self.prev_il_sec is None:
            os.environ.pop("INVENTORY_COOKIE_SECURE", None)
        else:
            os.environ["INVENTORY_COOKIE_SECURE"] = self.prev_il_sec
        self.tmp.cleanup()

    def _insert_sale(
        self,
        *,
        occurred_at: str,
        source: str,
        external_id: str,
        payment_type: str,
        items: list[tuple[int, str, float, int]],
    ) -> int:
        total_cents = sum(int(round(qty * unit_cents)) for _, _, qty, unit_cents in items)
        conn = get_connection()
        try:
            cur = conn.execute(
                """
                INSERT INTO sales (
                    merchant_id, source, external_id, occurred_at, status,
                    payment_type, total_cents, created_at
                ) VALUES (?, ?, ?, ?, 'completed', ?, ?, ?)
                """,
                (self.mid, source, external_id, occurred_at, payment_type, total_cents, occurred_at),
            )
            sale_id = int(cur.lastrowid)
            for sku_id, name, qty, unit_cents in items:
                conn.execute(
                    """
                    INSERT INTO sale_items (
                        sale_id, sku_id, name_snapshot,
                        quantity, unit_price_cents
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (sale_id, sku_id, name, qty, unit_cents),
                )
            conn.commit()
            return sale_id
        finally:
            conn.close()

    def test_unified_pnl_channels_receipt_index_and_zip_packet(self):
        # Customer with formula-like name to test CSV injection neutralization
        cid = save_customer(self.uid, name="=SUM(1+1) Buyer", email="buyer@example.com")

        # Homestead batch + paid whole harvest (Jan) + carcass share (Feb) + bulk & live sales (Mar)
        bid = save_batch(
            {
                "name": "2026 Pasture Pork",
                "species": "pig",
                "start_date": "2026-01-01",
                "quantity": 4,
                "lifecycle_type": "direct_arrival",
                "sale_price_per_lb": 5.0,
            },
            user_id=self.uid,
        )
        # Whole harvest ($300, paid Jan 2026, $50 processing fee with receipt)
        hv_whole = add_batch_harvest(
            batch_id=bid,
            harvest_date="2026-01-15",
            head_count=1,
            dressed_lbs=60.0,
            processing_cost_total=50.0,
            notes="Whole hog",
            receipt_url="https://drive.example.com/rec-proc.pdf",
            for_sale=1,
        )
        conn = get_connection()
        try:
            conn.execute(
                "UPDATE batch_harvests SET payment_status='paid', payment_method='check', paid_at='2026-01-20', actual_sale_price=300.0 WHERE id = ?",
                (hv_whole,),
            )
            conn.commit()
        finally:
            conn.close()

        # Carcass share ($200, paid Feb 2026)
        hv_split = create_harvest_with_shares(
            bid,
            "2026-02-10",
            dressed_lbs=80.0,
            processing_cost_total=40.0,
            split_mode="halves",
            for_sale=True,
        )
        sh_ids = [
            int(s["id"])
            for s in list_batch_harvest_shares(bid, user_id=self.uid)
            if int(s["harvest_id"]) == int(hv_split)
        ]
        update_share_assignment(
            self.uid,
            bid,
            sh_ids[0],
            customer_id=cid,
            for_sale=True,
            actual_sale_price=200.0,
            payment_status="paid",
            payment_method="venmo",
            paid_date="2026-02-15",
        )

        # Bulk Meat Sale ($150, Mar) and Live Animal Sale ($100, Mar)
        add_batch_sale(
            bid,
            "2026-03-05",
            "Customer Sale",
            30.0,
            150.0,
            notes="=1+1 Bulk box",
            payment_method="cash",
            customer_id=cid,
        )
        add_batch_sale(
            bid,
            "2026-03-10",
            "Live Sale",
            0.0,
            100.0,
            notes="Live feeder pig",
            payment_method="cash",
            head_count=1,
        )

        # Homestead expenses: Feed ($80, receipt), Livestock / Chicks ($120, no receipt)
        add_batch_feed_log(
            bid,
            "2026-01-10",
            "Grower",
            4.0,
            200.0,
            80.0,
            notes="=HYPERLINK(\"http://evil\")",
            receipt_url="https://drive.example.com/rec-feed.pdf",
            vendor="+Feed Co",
        )
        add_farm_expense(
            self.uid,
            expense_date="2026-01-05",
            vendor="Hatchery",
            category="Livestock / Chicks",
            amount=120.0,
            batch_id=bid,
            notes="Feeder piglets for resale",
        )

        # Iron Ledger SKUs: product + fee item
        sku_pork = _insert_sku(self.mid, name="Pork Chops", sku_code="PK-1", price_cents=2500, on_hand=10)
        sku_fee = _insert_sku(self.mid, name="Card Fee", sku_code="FEE-1", price_cents=200, item_type="fee")

        # Zettle POS ($50 product + $2 fee, Apr), Quick Sale ($40, May), Farm Stand ($30, Jun)
        self._insert_sale(
            occurred_at="2026-04-12T15:00:00+00:00",
            source="zettle",
            external_id="z-sale-1",
            payment_type="card",
            items=[(sku_pork, "Pork Chops", 2, 2500), (sku_fee, "Card Fee", 1, 200)],
        )
        self._insert_sale(
            occurred_at="2026-05-10T16:00:00+00:00",
            source="cash",
            external_id="qs-1",
            payment_type="cash",
            items=[(sku_pork, "Pork Chops", 1, 4000)],
        )
        self._insert_sale(
            occurred_at="2026-06-15T16:00:00+00:00",
            source="cash",
            external_id="shop-order-77",
            payment_type="venmo",
            items=[(sku_pork, "Pork Chops", 1, 3000)],
        )

        # POS Supply purchase ($25.00 + $5.00 shipping = $30.00)
        sup = create_consumable(self.mid, "Vacuum Bags", base_unit="each")
        record_consumable_purchase(
            self.mid,
            sup["id"],
            quantity=50,
            unit="each",
            item_cost_cents=2500,
            shipping_cents=500,
            vendor="PackCo",
            note="Bags order",
        )
        # Backdate consumable purchase to 2026-04-02 for deterministic year assertions
        conn = get_connection()
        try:
            conn.execute("UPDATE consumable_ledger SET created_at = '2026-04-02T12:00:00+00:00'")
            conn.commit()
        finally:
            conn.close()

        # Market booth & travel fees ($35 + $15 = $50)
        mp_id = save_marketplace(self.mid, "Riverfront Market", "", 3500, 1500)
        save_market_day(self.mid, "2026-04-12", mp_id, 3500, 1500, "", "Spring opening")

        books = build_unified_tax_books(self.uid, merchant_id=self.mid, tax_year=2026)

        # Verify channels
        ch = books["pnl_summary"]["channels"]
        self.assertAlmostEqual(ch["homestead_harvests"], 300.0, places=2)
        self.assertAlmostEqual(ch["homestead_shares"], 200.0, places=2)
        self.assertAlmostEqual(ch["homestead_batch_sales"], 150.0, places=2)
        self.assertAlmostEqual(ch["homestead_live_sales"], 100.0, places=2)
        self.assertAlmostEqual(ch["ledger_zettle"], 50.0, places=2)
        self.assertAlmostEqual(ch["ledger_quick_sale"], 40.0, places=2)
        self.assertAlmostEqual(ch["ledger_farm_stand"], 30.0, places=2)

        # Verify totals: homestead = 750, ledger product = 120, gross = 870
        # expenses = processing(50+40) + feed(80) + livestock(120) + supplies(30) + market(50) + fee_item(2) = 372
        self.assertAlmostEqual(books["totals"]["homestead_income"], 750.0, places=2)
        self.assertAlmostEqual(books["totals"]["ledger_income"], 120.0, places=2)
        self.assertAlmostEqual(books["totals"]["gross_income"], 870.0, places=2)
        self.assertAlmostEqual(books["totals"]["total_expenses"], 372.0, places=2)
        self.assertAlmostEqual(books["totals"]["estimated_net"], 498.0, places=2)

        # Verify payment methods
        pm = books["pnl_summary"]["by_payment_method"]
        self.assertAlmostEqual(pm["check"], 300.0, places=2)
        self.assertAlmostEqual(pm["cash"], 290.0, places=2)  # 150 + 100 + 40
        self.assertAlmostEqual(pm["venmo"], 230.0, places=2)  # 200 + 30
        self.assertAlmostEqual(pm["card"], 50.0, places=2)

        # Verify income_entries count (4 homestead + 3 ledger = 7)
        self.assertEqual(len(books["income_entries"]), 7)

        # Verify livestock resale callout
        self.assertAlmostEqual(books["pnl_summary"]["livestock_resale_cost_callout"], 120.0, places=2)

        # Verify sequential REC-XXXX receipt index IDs
        rec_ids = [e["receipt_index_id"] for e in books["entries"] if e.get("receipt_index_id")]
        self.assertEqual(rec_ids, ["REC-0001", "REC-0002"])

        # Verify 12-month P&L sums accurately
        monthly = books["pnl_summary"]["monthly_pnl"]
        self.assertEqual(len(monthly), 12)
        self.assertAlmostEqual(sum(m["gross_income"] for m in monthly), 870.0, places=2)
        self.assertAlmostEqual(sum(m["total_expenses"] for m in monthly), 372.0, places=2)
        self.assertAlmostEqual(sum(m["net_profit"] for m in monthly), 498.0, places=2)

        # Verify financials page renders 200 and includes packet link & P&L card
        r_fin = self.owner_hs.get("/financials?tab=taxes&year=2026")
        self.assertEqual(r_fin.status_code, 200)
        self.assertIn("/financials/schedule-f-packet.zip?year=2026", r_fin.text)
        self.assertIn("REC-0001", r_fin.text)

        # Verify ZIP download returns valid ZIP_DEFLATED with 6 expected files and safe CSV cells
        r_zip = self.owner_hs.get("/financials/schedule-f-packet.zip?year=2026")
        self.assertEqual(r_zip.status_code, 200)
        self.assertIn("application/zip", r_zip.headers.get("content-type", ""))
        with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
            names = set(zf.namelist())
            expected = {
                "schedule_f_summary_2026.csv",
                "income_ledger_2026.csv",
                "expense_ledger_2026.csv",
                "receipt_index_2026.csv",
                "monthly_pnl_2026.csv",
                "README_FOR_CPA.txt",
            }
            self.assertEqual(names, expected)
            for info in zf.infolist():
                self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)

            # Check formula injection protection across income & expense CSVs
            inc_csv = zf.read("income_ledger_2026.csv").decode("utf-8")
            for row in csv.reader(io.StringIO(inc_csv)):
                for cell in row:
                    self.assertFalse(
                        cell.startswith(("=", "+", "@", "\t", "\r")),
                        f"Unsafe CSV cell in income_ledger: {cell!r}",
                    )
            self.assertIn("'=SUM(1+1) Buyer", inc_csv)

            exp_csv = zf.read("expense_ledger_2026.csv").decode("utf-8")
            for row in csv.reader(io.StringIO(exp_csv)):
                for cell in row:
                    self.assertFalse(
                        cell.startswith(("=", "+", "@", "\t", "\r")),
                        f"Unsafe CSV cell in expense_ledger: {cell!r}",
                    )
            self.assertIn("'+Feed Co", exp_csv)
            self.assertIn("REC-0001", exp_csv)

            rec_csv = zf.read("receipt_index_2026.csv").decode("utf-8")
            self.assertIn("REC-0001", rec_csv)
            self.assertIn("REC-0002", rec_csv)

        # Staff role receives 403 on schedule-f-packet.zip
        r_staff = self.staff_hs.get("/financials/schedule-f-packet.zip?year=2026")
        self.assertEqual(r_staff.status_code, 403)


if __name__ == "__main__":
    unittest.main()
