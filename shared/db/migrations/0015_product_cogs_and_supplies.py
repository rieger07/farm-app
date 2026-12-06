"""Add opt-in product COGS, consumables ledger, and SKU recipes tables."""

from __future__ import annotations

import sqlite3

VERSION = 15
NAME = "product_cogs_and_supplies"


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, ddl_type: str
) -> None:
    cols = {
        str(row["name"]).lower()
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column.lower() not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def upgrade(conn: sqlite3.Connection) -> None:
    """Create consumables, recipe builds, and historical sale unit COGS columns."""
    _add_column_if_missing(
        conn,
        "merchants",
        "cogs_enabled",
        "INTEGER NOT NULL DEFAULT 0",
    )
    _add_column_if_missing(
        conn,
        "sale_items",
        "unit_cost_mills",
        "INTEGER",
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS consumables (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT '',
            supplier TEXT NOT NULL DEFAULT '',
            base_unit TEXT NOT NULL DEFAULT 'each',
            track_stock INTEGER NOT NULL DEFAULT 0,
            low_stock_threshold REAL NOT NULL DEFAULT 0,
            unit_cost_mills INTEGER NOT NULL DEFAULT 0,
            last_unit_cost_mills INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_consumables_merchant"
        " ON consumables(merchant_id, active)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS consumable_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL,
            consumable_id INTEGER NOT NULL,
            delta REAL NOT NULL DEFAULT 0,
            purchase_qty REAL,
            purchase_unit TEXT NOT NULL DEFAULT '',
            item_cost_cents INTEGER NOT NULL DEFAULT 0,
            shipping_cents INTEGER NOT NULL DEFAULT 0,
            total_cost_cents INTEGER NOT NULL DEFAULT 0,
            unit_cost_mills INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL CHECK (
                reason IN ('initial', 'purchase', 'production', 'adjustment', 'price_update')
            ),
            vendor TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '',
            stock_ledger_id INTEGER,
            created_by INTEGER,
            created_at TEXT NOT NULL,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE,
            FOREIGN KEY (consumable_id) REFERENCES consumables(id) ON DELETE CASCADE,
            FOREIGN KEY (stock_ledger_id) REFERENCES stock_ledger(id) ON DELETE CASCADE,
            FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cons_ledger_item"
        " ON consumable_ledger(merchant_id, consumable_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_cons_ledger_stock"
        " ON consumable_ledger(stock_ledger_id) WHERE stock_ledger_id IS NOT NULL"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sku_cost_profiles (
            sku_id INTEGER PRIMARY KEY,
            merchant_id INTEGER NOT NULL,
            yield_qty REAL NOT NULL DEFAULT 1,
            flat_cost_cents INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            FOREIGN KEY (sku_id) REFERENCES skus(id) ON DELETE CASCADE,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sku_cost_profiles_merchant"
        " ON sku_cost_profiles(merchant_id)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sku_recipe_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL,
            sku_id INTEGER NOT NULL,
            consumable_id INTEGER NOT NULL,
            quantity REAL NOT NULL,
            unit TEXT NOT NULL,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE,
            FOREIGN KEY (sku_id) REFERENCES skus(id) ON DELETE CASCADE,
            FOREIGN KEY (consumable_id) REFERENCES consumables(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sku_recipe_sku"
        " ON sku_recipe_items(merchant_id, sku_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sku_recipe_cons"
        " ON sku_recipe_items(merchant_id, consumable_id)"
    )
