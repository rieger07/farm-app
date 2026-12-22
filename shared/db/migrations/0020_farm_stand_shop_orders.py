"""Add Farm Stand public storefront columns and shop_orders tables."""

from __future__ import annotations

import sqlite3

VERSION = 20
NAME = "farm_stand_shop_orders"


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
    """Add storefront settings columns and shop order hold tables."""
    _add_column_if_missing(conn, "merchants", "shop_slug", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(conn, "merchants", "shop_enabled", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "merchants", "shop_porch_enabled", "INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing(
        conn, "merchants", "shop_market_hold_enabled", "INTEGER NOT NULL DEFAULT 1"
    )
    _add_column_if_missing(
        conn, "merchants", "shop_pickup_instructions", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(conn, "merchants", "shop_market_label", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(conn, "skus", "listed_on_shop", "INTEGER NOT NULL DEFAULT 0")

    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_merchants_shop_slug"
        " ON merchants(shop_slug) WHERE shop_slug != ''"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shop_orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL,
            order_code TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'held',
            fulfillment_type TEXT NOT NULL DEFAULT 'porch',
            fulfillment_label TEXT NOT NULL DEFAULT '',
            customer_name TEXT NOT NULL,
            customer_phone TEXT NOT NULL DEFAULT '',
            customer_email TEXT NOT NULL DEFAULT '',
            pickup_note TEXT NOT NULL DEFAULT '',
            payment_method TEXT NOT NULL DEFAULT 'venmo',
            payment_status TEXT NOT NULL DEFAULT 'unpaid',
            total_cents INTEGER NOT NULL DEFAULT 0,
            sale_id INTEGER,
            packed_at TEXT NOT NULL DEFAULT '',
            completed_at TEXT NOT NULL DEFAULT '',
            cancelled_at TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS shop_order_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL,
            sku_id INTEGER NOT NULL,
            name_snapshot TEXT NOT NULL,
            unit_label TEXT NOT NULL DEFAULT 'each',
            quantity REAL NOT NULL,
            unit_price_cents INTEGER NOT NULL,
            subtotal_cents INTEGER NOT NULL,
            stock_ledger_id INTEGER,
            FOREIGN KEY (order_id) REFERENCES shop_orders(id) ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_shop_orders_merchant_status"
        " ON shop_orders(merchant_id, status, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_shop_orders_code"
        " ON shop_orders(merchant_id, order_code)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_shop_order_items_order"
        " ON shop_order_items(order_id)"
    )
