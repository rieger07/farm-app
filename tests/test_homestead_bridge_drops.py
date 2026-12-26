from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest

from shared.bridge import (
    DEFAULT_FARM_BASE_URL,
    get_farm_base_url,
    list_public_homestead_drops_for_merchant,
)
from shared.db import get_connection, migrate


class HomesteadBridgeDropsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = os.environ.get("FARM_DB_PATH")
        self.prev_farm_url = os.environ.get("FARM_BASE_URL")
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "bridge_drops.db")
        os.environ.pop("FARM_BASE_URL", None)
        migrate()

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("FARM_DB_PATH", None)
        else:
            os.environ["FARM_DB_PATH"] = self.prev_db
        if self.prev_farm_url is None:
            os.environ.pop("FARM_BASE_URL", None)
        else:
            os.environ["FARM_BASE_URL"] = self.prev_farm_url
        self.tmp.cleanup()

    def _create_user(self, conn: sqlite3.Connection, username: str) -> int:
        cur = conn.execute(
            """
            INSERT INTO users (
                username, display_name, password_hash, password_salt, is_admin, created_at
            ) VALUES (?, ?, 'hash', 'salt', 0, '2026-01-01T00:00:00')
            """,
            (username, username.title()),
        )
        return int(cur.lastrowid)

    def _create_merchant(self, conn: sqlite3.Connection, name: str) -> int:
        cur = conn.execute(
            "INSERT INTO merchants (name, created_at) VALUES (?, '2026-01-01T00:00:00')",
            (name,),
        )
        return int(cur.lastrowid)

    def _add_member(
        self, conn: sqlite3.Connection, merchant_id: int, user_id: int, role: str = "owner"
    ) -> None:
        conn.execute(
            """
            INSERT INTO merchant_members (merchant_id, user_id, role, created_at)
            VALUES (?, ?, ?, '2026-01-01T00:00:00')
            """,
            (merchant_id, user_id, role),
        )

    def _create_customer(self, conn: sqlite3.Connection, user_id: int, name: str) -> int:
        cur = conn.execute(
            """
            INSERT INTO customers (user_id, name, created_at)
            VALUES (?, ?, '2026-01-01T00:00:00')
            """,
            (user_id, name),
        )
        return int(cur.lastrowid)

    def _create_batch(
        self,
        conn: sqlite3.Connection,
        user_id: int,
        *,
        name: str,
        species: str = "Cornish Cross",
        quantity: int = 30,
        start_date: str = "2026-05-01",
        end_date: str | None = None,
        days_to_birth: int = 0,
        weeks_to_proc: int = 8,
        picking_enabled: int = 0,
        picking_slug: str | None = "",
        preorder_enabled: int = 0,
        preorder_cap: int | None = None,
        pickup_date: str = "",
        active: int = 1,
        historic_incomplete: int = 0,
        sale_unit: str = "whole",
    ) -> int:
        resolved_end = end_date if end_date is not None else start_date
        cur = conn.execute(
            """
            INSERT INTO batches (
                user_id, name, species, quantity, start_date, end_date,
                days_to_birth, weeks_to_proc, feed_total,
                picking_enabled, picking_slug, preorder_enabled, preorder_cap,
                pickup_date, active, historic_incomplete, sale_unit, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 15.0, ?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00')
            """,
            (
                user_id,
                name,
                species,
                quantity,
                start_date,
                resolved_end,
                days_to_birth,
                weeks_to_proc,
                picking_enabled,
                picking_slug,
                preorder_enabled,
                preorder_cap,
                pickup_date,
                active,
                historic_incomplete,
                sale_unit,
            ),
        )
        return int(cur.lastrowid)

    def test_get_farm_base_url_validation_and_fallback(self):
        self.assertEqual(get_farm_base_url(), DEFAULT_FARM_BASE_URL)

        os.environ["FARM_BASE_URL"] = "  https://farm.example.com///  "
        self.assertEqual(get_farm_base_url(), "https://farm.example.com")

        os.environ["FARM_BASE_URL"] = "http://localhost:8501/"
        self.assertEqual(get_farm_base_url(), "http://localhost:8501")

        for bad in (
            "",
            "   ",
            "javascript:alert(1)",
            "ftp://farm.example.com",
            "farm.example.com",
            "https://",
            "https://farm.example.com?a=1",
            "https://farm.example.com#frag",
            "https://farm.example.com/has space",
        ):
            os.environ["FARM_BASE_URL"] = bad
            self.assertEqual(get_farm_base_url(), DEFAULT_FARM_BASE_URL, f"bad={bad!r}")

    def test_multi_tenant_isolation(self):
        with get_connection() as conn:
            u1_owner = self._create_user(conn, "u1_owner")
            u1_mgr = self._create_user(conn, "u1_mgr")
            u2_owner = self._create_user(conn, "u2_owner")
            u_orphan = self._create_user(conn, "u_orphan")

            m1 = self._create_merchant(conn, "Meadow Farm")
            m2 = self._create_merchant(conn, "Valley Ranch")
            self._add_member(conn, m1, u1_owner, "owner")
            self._add_member(conn, m1, u1_mgr, "manager")
            self._add_member(conn, m2, u2_owner, "owner")

            b1 = self._create_batch(
                conn,
                u1_owner,
                name="Meadow Spring Chicken",
                preorder_enabled=1,
                picking_slug="meadow-spring",
            )
            b2 = self._create_batch(
                conn,
                u1_mgr,
                name="Meadow Fall Turkey",
                species="Heritage Turkey",
                preorder_enabled=1,
                picking_slug="meadow-turkey",
            )
            b_other = self._create_batch(
                conn,
                u2_owner,
                name="Valley Pork",
                species="Pasture Pork",
                preorder_enabled=1,
                picking_slug="valley-pork",
            )
            self._create_batch(
                conn,
                u_orphan,
                name="Orphan Drop",
                preorder_enabled=1,
                picking_slug="orphan-drop",
            )
            conn.commit()

            m1_drops = list_public_homestead_drops_for_merchant(conn, m1)
            self.assertEqual({d["batch_id"] for d in m1_drops}, {b1, b2})
            self.assertNotIn(b_other, {d["batch_id"] for d in m1_drops})

            m2_drops = list_public_homestead_drops_for_merchant(conn, m2)
            self.assertEqual([d["batch_id"] for d in m2_drops], [b_other])

            self.assertEqual(list_public_homestead_drops_for_merchant(conn, 999999), [])
            self.assertEqual(list_public_homestead_drops_for_merchant(conn, 0), [])

    def test_active_preorder_drop_urls_and_available_count(self):
        os.environ["FARM_BASE_URL"] = "https://custom.homestead.test/"
        with get_connection() as conn:
            uid = self._create_user(conn, "farmer_po")
            mid = self._create_merchant(conn, "Sunrise Farm")
            self._add_member(conn, mid, uid)
            cid = self._create_customer(conn, uid, "Jane Buyer")

            bid = self._create_batch(
                conn,
                uid,
                name="Thanksgiving Turkeys",
                species="Broad Breasted Bronze",
                quantity=25,
                start_date="2026-06-01",
                end_date="2026-06-01",
                weeks_to_proc=20,
                preorder_enabled=1,
                preorder_cap=20,
                picking_slug="thanksgiving-2026",
                pickup_date="2026-11-21",
            )
            # 6 reserved, 2 waitlist, 3 cancelled -> 14 spots remaining.
            conn.execute(
                """
                INSERT INTO batch_preorders (batch_id, user_id, customer_id, quantity, status, created_at)
                VALUES (?, ?, ?, 6, 'reserved', '2026-06-10T00:00:00'),
                       (?, ?, ?, 2, 'waitlist', '2026-06-11T00:00:00'),
                       (?, ?, ?, 3, 'cancelled', '2026-06-12T00:00:00')
                """,
                (bid, uid, cid, bid, uid, cid, bid, uid, cid),
            )
            conn.commit()

            drops = list_public_homestead_drops_for_merchant(conn, mid)
            self.assertEqual(len(drops), 1)
            d = drops[0]
            self.assertEqual(
                set(d.keys()),
                {
                    "batch_id",
                    "name",
                    "species",
                    "kind",
                    "slug",
                    "path",
                    "url",
                    "status_label",
                    "harvest_date",
                    "pickup_date",
                    "available_count",
                },
            )
            self.assertEqual(d["batch_id"], bid)
            self.assertEqual(d["name"], "Thanksgiving Turkeys")
            self.assertEqual(d["species"], "Broad Breasted Bronze")
            self.assertEqual(d["kind"], "preorder")
            self.assertEqual(d["slug"], "thanksgiving-2026")
            self.assertEqual(d["path"], "/reserve/thanksgiving-2026")
            self.assertEqual(d["url"], "https://custom.homestead.test/reserve/thanksgiving-2026")
            self.assertEqual(d["status_label"], "Pre-Orders Open")
            self.assertEqual(d["harvest_date"], "2026-10-19")
            self.assertEqual(d["pickup_date"], "2026-11-21")
            self.assertEqual(d["available_count"], 14)

            # Invalid explicit base_url falls back safely to DEFAULT_FARM_BASE_URL.
            safe_drops = list_public_homestead_drops_for_merchant(
                conn, mid, base_url="javascript:alert(1)"
            )
            self.assertEqual(
                safe_drops[0]["url"],
                f"{DEFAULT_FARM_BASE_URL}/reserve/thanksgiving-2026",
            )

    def test_active_picking_drop_whole_and_share_modes(self):
        with get_connection() as conn:
            uid = self._create_user(conn, "farmer_pick")
            mid = self._create_merchant(conn, "Oak Ridge")
            self._add_member(conn, mid, uid)
            cid = self._create_customer(conn, uid, "Sam Picker")

            # Whole-bird picking batch: 3 unclaimed for-sale, 1 claimed, 1 personal (for_sale=0).
            b_birds = self._create_batch(
                conn,
                uid,
                name="June Broilers",
                species="Cornish Cross",
                quantity=10,
                picking_enabled=1,
                picking_slug="june-broilers",
                pickup_date="2026-06-28",
            )
            conn.executemany(
                """
                INSERT INTO batch_harvests (
                    batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                    customer_id, for_sale, created_at
                ) VALUES (?, '2026-06-26', 1, 5.2, 5.0, ?, ?, '2026-06-26T00:00:00')
                """,
                [
                    (b_birds, None, 1),
                    (b_birds, None, 1),
                    (b_birds, None, 1),
                    (b_birds, cid, 1),
                    (b_birds, None, 0),
                ],
            )

            # Share-mode picking batch: 1 unclaimed half-share, 1 claimed half-share, 1 personal share.
            b_pigs = self._create_batch(
                conn,
                uid,
                name="Autumn Pork",
                species="Berkshire Pig",
                quantity=2,
                picking_enabled=1,
                picking_slug="autumn-pork",
                sale_unit="shares",
                pickup_date="2026-10-15",
            )
            h_cur = conn.execute(
                """
                INSERT INTO batch_harvests (
                    batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                    for_sale, created_at
                ) VALUES (?, '2026-10-05', 1, 180.0, 150.0, 1, '2026-10-05T00:00:00')
                """,
                (b_pigs,),
            )
            hid = int(h_cur.lastrowid)
            conn.executemany(
                """
                INSERT INTO harvest_shares (
                    harvest_id, batch_id, share_slot, share_fraction, customer_id, for_sale, created_at
                ) VALUES (?, ?, ?, 0.5, ?, ?, '2026-10-05T00:00:00')
                """,
                [
                    (hid, b_pigs, "half_a", None, 1),
                    (hid, b_pigs, "half_b", cid, 1),
                    (hid, b_pigs, "personal", None, 0),
                ],
            )
            conn.commit()

            drops = list_public_homestead_drops_for_merchant(
                conn, mid, base_url="https://farm.oakridge.test/"
            )
            self.assertEqual([d["batch_id"] for d in drops], [b_birds, b_pigs])

            bird_drop = drops[0]
            self.assertEqual(bird_drop["kind"], "picking")
            self.assertEqual(bird_drop["path"], "/pick/june-broilers")
            self.assertEqual(bird_drop["url"], "https://farm.oakridge.test/pick/june-broilers")
            self.assertEqual(bird_drop["status_label"], "Live Picking")
            self.assertEqual(bird_drop["harvest_date"], "2026-06-26")
            self.assertEqual(bird_drop["available_count"], 3)

            pig_drop = drops[1]
            self.assertEqual(pig_drop["kind"], "picking")
            self.assertEqual(pig_drop["path"], "/pick/autumn-pork")
            self.assertEqual(pig_drop["available_count"], 1)

    def test_both_flags_enabled_prefers_picking_with_unclaimed_else_preorder(self):
        with get_connection() as conn:
            uid = self._create_user(conn, "farmer_dual")
            mid = self._create_merchant(conn, "Dual Creek")
            self._add_member(conn, mid, uid)

            b_with_harvest = self._create_batch(
                conn,
                uid,
                name="Harvested Dual",
                quantity=10,
                picking_enabled=1,
                preorder_enabled=1,
                picking_slug="dual-harvested",
            )
            conn.execute(
                """
                INSERT INTO batch_harvests (
                    batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                    customer_id, for_sale, created_at
                ) VALUES (?, '2026-07-02', 1, 4.8, 5.0, NULL, 1, '2026-07-02T00:00:00'),
                         (?, '2026-07-02', 1, 5.1, 5.0, NULL, 1, '2026-07-02T00:00:00')
                """,
                (b_with_harvest, b_with_harvest),
            )

            b_no_harvest = self._create_batch(
                conn,
                uid,
                name="Upcoming Dual",
                quantity=12,
                picking_enabled=1,
                preorder_enabled=1,
                picking_slug="dual-upcoming",
            )
            conn.commit()

            drops = list_public_homestead_drops_for_merchant(conn, mid)
            self.assertEqual(len(drops), 2)
            # Picking drop ordered before preorder drop; each batch appears once.
            self.assertEqual(drops[0]["batch_id"], b_with_harvest)
            self.assertEqual(drops[0]["kind"], "picking")
            self.assertEqual(drops[0]["path"], "/pick/dual-harvested")
            self.assertEqual(drops[0]["available_count"], 2)

            self.assertEqual(drops[1]["batch_id"], b_no_harvest)
            self.assertEqual(drops[1]["kind"], "preorder")
            self.assertEqual(drops[1]["path"], "/reserve/dual-upcoming")
            self.assertEqual(drops[1]["available_count"], 12)

    def test_excludes_disabled_archived_completed_and_missing_slug(self):
        with get_connection() as conn:
            uid = self._create_user(conn, "farmer_excl")
            mid = self._create_merchant(conn, "Filter Farm")
            self._add_member(conn, mid, uid)
            cid = self._create_customer(conn, uid, "Buyer")

            # Disabled
            self._create_batch(
                conn, uid, name="Disabled", picking_enabled=0, preorder_enabled=0, picking_slug="disabled-1"
            )
            # Archived (active=0)
            self._create_batch(
                conn, uid, name="Archived", preorder_enabled=1, picking_slug="archived-1", active=0
            )
            # Historic incomplete
            self._create_batch(
                conn,
                uid,
                name="Historic",
                preorder_enabled=1,
                picking_slug="historic-1",
                historic_incomplete=1,
            )
            # Empty / NULL slug
            self._create_batch(conn, uid, name="No Slug", preorder_enabled=1, picking_slug="")
            self._create_batch(conn, uid, name="Null Slug", preorder_enabled=1, picking_slug=None)

            # Sold-out picking (all harvested birds claimed)
            b_sold_pick = self._create_batch(
                conn, uid, name="Sold Out Pick", quantity=2, picking_enabled=1, picking_slug="sold-pick"
            )
            conn.execute(
                """
                INSERT INTO batch_harvests (
                    batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                    customer_id, for_sale, created_at
                ) VALUES (?, '2026-07-01', 1, 5.0, 5.0, ?, 1, '2026-07-01T00:00:00'),
                         (?, '2026-07-01', 1, 5.0, 5.0, ?, 1, '2026-07-01T00:00:00')
                """,
                (b_sold_pick, cid, b_sold_pick, cid),
            )

            # Completed preorder batch (all birds harvested and claimed)
            b_done_po = self._create_batch(
                conn, uid, name="Completed PO", quantity=2, preorder_enabled=1, picking_slug="done-po"
            )
            conn.execute(
                """
                INSERT INTO batch_harvests (
                    batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                    customer_id, for_sale, created_at
                ) VALUES (?, '2026-07-01', 2, 10.0, 10.0, ?, 1, '2026-07-01T00:00:00')
                """,
                (b_done_po, cid),
            )
            conn.commit()

            self.assertEqual(list_public_homestead_drops_for_merchant(conn, mid), [])

    def test_deterministic_ordering(self):
        with get_connection() as conn:
            uid = self._create_user(conn, "farmer_order")
            mid = self._create_merchant(conn, "Order Acres")
            self._add_member(conn, mid, uid)

            b_po_late = self._create_batch(
                conn,
                uid,
                name="Late Preorder",
                preorder_enabled=1,
                picking_slug="po-late",
                start_date="2026-09-01",
                weeks_to_proc=8,
            )
            b_po_early = self._create_batch(
                conn,
                uid,
                name="Early Preorder",
                preorder_enabled=1,
                picking_slug="po-early",
                start_date="2026-06-01",
                weeks_to_proc=8,
            )
            b_pick_late = self._create_batch(
                conn,
                uid,
                name="Late Pick",
                picking_enabled=1,
                picking_slug="pick-late",
            )
            b_pick_early = self._create_batch(
                conn,
                uid,
                name="Early Pick",
                picking_enabled=1,
                picking_slug="pick-early",
            )
            conn.execute(
                """
                INSERT INTO batch_harvests (
                    batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                    customer_id, for_sale, created_at
                ) VALUES (?, '2026-08-15', 1, 5.0, 5.0, NULL, 1, '2026-08-15T00:00:00'),
                         (?, '2026-07-05', 1, 5.0, 5.0, NULL, 1, '2026-07-05T00:00:00')
                """,
                (b_pick_late, b_pick_early),
            )
            conn.commit()

            drops = list_public_homestead_drops_for_merchant(conn, mid)
            self.assertEqual(
                [d["batch_id"] for d in drops],
                [b_pick_early, b_pick_late, b_po_early, b_po_late],
            )

    def test_missing_batches_table_and_default_row_factory(self):
        bare = sqlite3.connect(":memory:")
        try:
            self.assertEqual(list_public_homestead_drops_for_merchant(bare, 1), [])
        finally:
            bare.close()

        # Verify default tuple row_factory (without sqlite3.Row) works on migrated DB.
        raw_conn = sqlite3.connect(os.environ["FARM_DB_PATH"])
        try:
            uid = self._create_user(raw_conn, "raw_user")
            mid = self._create_merchant(raw_conn, "Raw Farm")
            self._add_member(raw_conn, mid, uid)
            bid = self._create_batch(
                raw_conn, uid, name="Raw Drop", preorder_enabled=1, picking_slug="raw-drop"
            )
            raw_conn.commit()

            drops = list_public_homestead_drops_for_merchant(raw_conn, mid)
            self.assertEqual(len(drops), 1)
            self.assertEqual(drops[0]["batch_id"], bid)
        finally:
            raw_conn.close()


if __name__ == "__main__":
    unittest.main()
