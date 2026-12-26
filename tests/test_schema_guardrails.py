import ast
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest

from shared.db import get_connection, list_migrations, migrate

REPO_ROOT = Path(__file__).resolve().parent.parent
DDL_PATTERN = re.compile(r"\b(?:CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)|ALTER\s+TABLE)\b", re.IGNORECASE)


def _iter_non_docstring_ast_strings(source: str, filename: str) -> list[tuple[int, str]]:
    """Return (lineno, value) for all string constants in Python source except module/class/def docstrings."""
    tree = ast.parse(source, filename=filename)
    docstring_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                docstring_nodes.add(id(node.body[0].value))

    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in docstring_nodes:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append((getattr(node, "lineno", 0), node.value))
        elif isinstance(node, ast.JoinedStr):
            joined = "".join(
                v.value for v in node.values
                if isinstance(v, ast.Constant) and isinstance(v.value, str)
            )
            if joined:
                out.append((getattr(node, "lineno", 0), joined))
    return out


class SchemaGuardrailsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_db = os.environ.get("FARM_DB_PATH")
        os.environ["FARM_DB_PATH"] = os.path.join(self.tmp.name, "guardrail.db")

    def tearDown(self):
        if self.prev_db is None:
            os.environ.pop("FARM_DB_PATH", None)
        else:
            os.environ["FARM_DB_PATH"] = self.prev_db
        self.tmp.cleanup()

    def test_no_ddl_outside_shared_migrations(self):
        """Forbid CREATE TABLE/INDEX and ALTER TABLE in runtime app modules outside shared/db/migrations/."""
        runtime_files: list[Path] = [REPO_ROOT / "app.py"]
        for pkg in ("homestead", "inventory", "shared"):
            pkg_dir = REPO_ROOT / pkg
            for py_path in sorted(pkg_dir.rglob("*.py")):
                rel = py_path.relative_to(REPO_ROOT).as_posix()
                if rel.startswith("shared/db/migrations/"):
                    continue
                runtime_files.append(py_path)

        violations: list[str] = []
        for py_path in runtime_files:
            rel = py_path.relative_to(REPO_ROOT).as_posix()
            source = py_path.read_text(encoding="utf-8")
            for lineno, text in _iter_non_docstring_ast_strings(source, rel):
                if DDL_PATTERN.search(text):
                    violations.append(f"{rel}:{lineno}: {text.strip()[:80]!r}")

        self.assertEqual(
            violations,
            [],
            "DDL statements must live exclusively in shared/db/migrations/:\n" + "\n".join(violations),
        )

    def test_migration_numbering_and_contract(self):
        migrations = list_migrations()
        self.assertGreaterEqual(len(migrations), 1)
        versions = [v for v, _, _ in migrations]
        self.assertEqual(versions, list(range(1, len(migrations) + 1)))
        for version, name, mod in migrations:
            self.assertEqual(mod.VERSION, version)
            self.assertTrue(name)
            self.assertTrue(callable(mod.upgrade))

    def test_migrate_idempotent_and_wal_enabled(self):
        first = migrate()
        expected = [v for v, _, _ in list_migrations()]
        self.assertEqual(first, expected)

        second = migrate()
        self.assertEqual(second, [])

        conn = get_connection()
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            applied = [
                int(r["version"])
                for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
            ]
            self.assertEqual(applied, expected)
        finally:
            conn.close()

    def test_migrate_upgrades_legacy_db_preserving_live_picking_slug(self):
        """Simulate an older pre-migration DB and verify safe column upgrades & slug preservation."""
        db_path = os.environ["FARM_DB_PATH"]
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    display_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    password_salt TEXT NOT NULL,
                    is_admin INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE merchants (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE marketplaces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    merchant_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    location TEXT NOT NULL DEFAULT '',
                    booth_fee_cents INTEGER NOT NULL DEFAULT 0,
                    travel_cost_cents INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE market_days (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    merchant_id INTEGER NOT NULL,
                    market_date TEXT NOT NULL,
                    marketplace_id INTEGER NOT NULL,
                    booth_fee_cents INTEGER NOT NULL DEFAULT 0,
                    travel_cost_cents INTEGER NOT NULL DEFAULT 0,
                    weather TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER,
                    name TEXT NOT NULL,
                    species TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    start_date TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    days_to_birth INTEGER NOT NULL,
                    weeks_to_proc INTEGER NOT NULL,
                    feed_total REAL NOT NULL,
                    picking_slug TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE egg_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    log_date TEXT NOT NULL,
                    total_collected INTEGER NOT NULL DEFAULT 0,
                    cracked_unusable INTEGER NOT NULL DEFAULT 0,
                    home_used INTEGER NOT NULL DEFAULT 0,
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );
                INSERT INTO batches (
                    id, user_id, name, species, quantity, start_date, end_date,
                    days_to_birth, weeks_to_proc, feed_total, picking_slug, created_at
                ) VALUES (
                    1, 1, 'Thanksgiving 2026', 'turkey chicks', 25, '2026-06-02', '2026-06-02',
                    0, 18, 75.0, 'live-turkey-2026', '2026-06-02T00:00:00'
                );
                INSERT INTO batches (
                    id, user_id, name, species, quantity, start_date, end_date,
                    days_to_birth, weeks_to_proc, feed_total, picking_slug, created_at
                ) VALUES (
                    2, 1, 'Summer Broilers', 'cornish cross', 30, '2026-06-01', '2026-06-01',
                    0, 8, 15.0, '', '2026-06-01T00:00:00'
                );
                """
            )
            conn.commit()
        finally:
            conn.close()

        applied = migrate()
        self.assertIn(1, applied)

        c2 = get_connection()
        try:
            m_cols = {r["name"] for r in c2.execute("PRAGMA table_info(merchants)").fetchall()}
            self.assertIn("venmo_handle", m_cols)
            self.assertIn("paypal_handle", m_cols)
            self.assertIn("cogs_enabled", m_cols)
            self.assertIn("timezone", m_cols)
            self.assertTrue(
                {
                    "shop_slug",
                    "shop_enabled",
                    "shop_porch_enabled",
                    "shop_market_hold_enabled",
                    "shop_pickup_instructions",
                    "shop_market_label",
                    "shop_access_mode",
                    "shop_access_pin",
                    "shop_max_open_holds",
                    "shop_hold_expiry_hours",
                }.issubset(m_cols)
            )

            md_cols = {r["name"] for r in c2.execute("PRAGMA table_info(market_days)").fetchall()}
            self.assertIn("status", md_cols)
            self.assertIn("starting_cash_cents", md_cols)

            eg_cols = {r["name"] for r in c2.execute("PRAGMA table_info(egg_logs)").fetchall()}
            self.assertIn("species", eg_cols)
            self.assertIn("created_by", eg_cols)
            self.assertIn("home_source", eg_cols)
            self.assertIn("home_packs", eg_cols)
            self.assertIn("ledger_sku_id", eg_cols)
            self.assertIn("ledger_entry_id", eg_cols)

            bf_cols = {r["name"] for r in c2.execute("PRAGMA table_info(batch_feed_logs)").fetchall()}
            self.assertIn("vendor", bf_cols)
            self.assertIn("receipt_group_id", bf_cols)

            lf_cols = {r["name"] for r in c2.execute("PRAGMA table_info(layer_feed_logs)").fetchall()}
            self.assertIn("vendor", lf_cols)
            self.assertIn("receipt_group_id", lf_cols)

            fe_cols = {r["name"] for r in c2.execute("PRAGMA table_info(farm_expenses)").fetchall()}
            self.assertIn("receipt_group_id", fe_cols)

            bh_cols = {r["name"] for r in c2.execute("PRAGMA table_info(batch_harvests)").fetchall()}
            self.assertIn("payment_method", bh_cols)
            self.assertIn("paid_at", bh_cols)
            self.assertIn("animal_label", bh_cols)
            self.assertIn("weight_basis", bh_cols)

            bs_cols = {r["name"] for r in c2.execute("PRAGMA table_info(batch_sales)").fetchall()}
            self.assertIn("payment_method", bs_cols)

            b_cols = {r["name"] for r in c2.execute("PRAGMA table_info(batches)").fetchall()}
            self.assertIn("sale_unit", b_cols)
            self.assertIn("customer_pays_butcher", b_cols)
            self.assertIn("butcher_name", b_cols)
            self.assertIn("historic_incomplete", b_cols)
            self.assertIn("source_herd_id", b_cols)
            self.assertIn("dam_animal_id", b_cols)
            self.assertIn("sire_animal_id", b_cols)

            po_cols = {r["name"] for r in c2.execute("PRAGMA table_info(batch_preorders)").fetchall()}
            self.assertIn("share_fraction", po_cols)
            self.assertIn("share_label", po_cols)

            hs_cols = {r["name"] for r in c2.execute("PRAGMA table_info(harvest_shares)").fetchall()}
            self.assertTrue({"harvest_id", "batch_id", "share_slot", "share_fraction", "butcher_notified_at", "customer_butcher_fee"}.issubset(hs_cols))

            tables = {
                r["name"]
                for r in c2.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            self.assertTrue(
                {"fiber_shearings", "fiber_mill_lots", "fiber_mill_lot_inputs", "fiber_lot_outputs"}.issubset(tables)
            )
            self.assertTrue({"farm_notes", "farm_note_comments"}.issubset(tables))
            self.assertIn("animal_health_events", tables)
            self.assertTrue(
                {"consumables", "consumable_ledger", "sku_cost_profiles", "sku_recipe_items", "sku_component_items"}.issubset(tables)
            )
            si_cols = {r["name"] for r in c2.execute("PRAGMA table_info(sale_items)").fetchall()}
            self.assertIn("unit_cost_mills", si_cols)
            sku_cols = {r["name"] for r in c2.execute("PRAGMA table_info(skus)").fetchall()}
            self.assertTrue(
                {
                    "listed_on_shop",
                    "site_sort_order",
                    "promo_kind",
                    "promo_badge",
                    "promo_price_cents",
                }.issubset(sku_cols)
            )
            self.assertTrue({"shop_orders", "shop_order_items"}.issubset(tables))
            so_cols = {r["name"] for r in c2.execute("PRAGMA table_info(shop_orders)").fetchall()}
            self.assertTrue({"client_ip", "expires_at", "cancel_reason"}.issubset(so_cols))
            sl_cols = {r["name"] for r in c2.execute("PRAGMA table_info(stock_ledger)").fetchall()}
            self.assertIn("parent_ledger_id", sl_cols)

            ha_cols = {r["name"] for r in c2.execute("PRAGMA table_info(herd_animals)").fetchall()}
            self.assertTrue(
                {
                    "fiber_grade",
                    "fleece_factors",
                    "dam_animal_id",
                    "sire_animal_id",
                    "dam_external_name",
                    "sire_external_name",
                    "source_batch_id",
                    "animal_purpose",
                    "retained_date",
                }.issubset(ha_cols)
            )

            fs_cols = {r["name"] for r in c2.execute("PRAGMA table_info(fiber_shearings)").fetchall()}
            self.assertTrue({"fiber_grade", "fleece_factors"}.issubset(fs_cols))

            ms_cols = {r["name"] for r in c2.execute("PRAGMA table_info(merchant_sites)").fetchall()}
            self.assertTrue(
                {
                    "preview_limit",
                    "show_homestead_drops",
                    "suspended_at",
                    "suspended_reason",
                    "section_order_json",
                }.issubset(ms_cols)
            )
            self.assertTrue(
                {"merchant_site_subscribers", "merchant_site_daily_stats"}.issubset(tables)
            )

            b1 = c2.execute("SELECT picking_slug, starter_weeks, lifecycle_type FROM batches WHERE id = 1").fetchone()
            self.assertEqual(b1["picking_slug"], "live-turkey-2026")
            self.assertIsNotNone(b1["starter_weeks"])
            self.assertIsNotNone(b1["lifecycle_type"])

            b2 = c2.execute("SELECT picking_slug FROM batches WHERE id = 2").fetchone()
            self.assertTrue(b2["picking_slug"])
        finally:
            c2.close()

    def test_migration_0027_merchant_site_polish_and_growth_idempotent(self):
        from shared.db.migrations import __name__ as migrations_pkg
        import importlib

        applied = migrate()
        self.assertIn(27, applied)

        m0027 = importlib.import_module(f"{migrations_pkg}.0027_merchant_site_polish_and_growth")

        conn = get_connection()
        try:
            ms_cols = {r["name"] for r in conn.execute("PRAGMA table_info(merchant_sites)").fetchall()}
            self.assertTrue(
                {
                    "preview_limit",
                    "show_homestead_drops",
                    "suspended_at",
                    "suspended_reason",
                }.issubset(ms_cols)
            )

            sub_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(merchant_site_subscribers)").fetchall()
            }
            self.assertEqual(
                sub_cols,
                {
                    "id",
                    "merchant_id",
                    "email",
                    "name",
                    "unsubscribe_token",
                    "created_at",
                    "unsubscribed_at",
                },
            )
            sub_indexes = {
                r["name"]
                for r in conn.execute("PRAGMA index_list(merchant_site_subscribers)").fetchall()
            }
            self.assertIn("idx_merchant_site_subscribers_active", sub_indexes)

            stats_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(merchant_site_daily_stats)").fetchall()
            }
            self.assertEqual(
                stats_cols,
                {
                    "merchant_id",
                    "stat_date",
                    "site_views",
                    "shop_clicks",
                    "contact_submits",
                    "drop_signups",
                },
            )

            # Re-running migration 0027 directly must be safe and idempotent.
            m0027.upgrade(conn)
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(migrate(), [])

    def test_migration_0028_site_layout_and_item_promotions_idempotent(self):
        from shared.db.migrations import __name__ as migrations_pkg
        import importlib

        applied = migrate()
        self.assertIn(28, applied)

        m0028 = importlib.import_module(f"{migrations_pkg}.0028_site_layout_and_item_promotions")

        conn = get_connection()
        try:
            ms_info = {
                r["name"]: r
                for r in conn.execute("PRAGMA table_info(merchant_sites)").fetchall()
            }
            self.assertIn("section_order_json", ms_info)
            self.assertEqual(ms_info["section_order_json"]["notnull"], 1)
            self.assertEqual(ms_info["section_order_json"]["dflt_value"], "''")

            sku_info = {
                r["name"]: r
                for r in conn.execute("PRAGMA table_info(skus)").fetchall()
            }
            self.assertTrue(
                {
                    "site_sort_order",
                    "promo_kind",
                    "promo_badge",
                    "promo_price_cents",
                }.issubset(sku_info.keys())
            )
            self.assertEqual(sku_info["site_sort_order"]["notnull"], 1)
            self.assertEqual(sku_info["site_sort_order"]["dflt_value"], "0")
            self.assertEqual(sku_info["promo_kind"]["notnull"], 1)
            self.assertEqual(sku_info["promo_kind"]["dflt_value"], "''")
            self.assertEqual(sku_info["promo_badge"]["notnull"], 1)
            self.assertEqual(sku_info["promo_badge"]["dflt_value"], "''")
            self.assertEqual(sku_info["promo_price_cents"]["notnull"], 0)
            self.assertIn(sku_info["promo_price_cents"]["dflt_value"], (None, "NULL"))

            # Re-running migration 0028 directly must be safe and idempotent.
            m0028.upgrade(conn)
            conn.commit()
        finally:
            conn.close()

        self.assertEqual(migrate(), [])

    def test_dockerfile_inventory_copies_shared_and_rules_exist(self):
        df_inv = (REPO_ROOT / "Dockerfile.inventory").read_text(encoding="utf-8")
        self.assertIn("COPY --chown=appuser:appgroup shared/ ./shared/", df_inv)
        self.assertTrue((REPO_ROOT / "AGENTS.md").is_file())
        self.assertTrue((REPO_ROOT / "CLAUDE.md").is_file())


if __name__ == "__main__":
    unittest.main()
