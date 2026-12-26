"""Add merchant site section ordering and SKU site sorting/promotion columns."""

from __future__ import annotations

import sqlite3

VERSION = 28
NAME = "site_layout_and_item_promotions"


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, ddl_type: str
) -> None:
    cols = {
        str(row["name"] if isinstance(row, sqlite3.Row) else row[1]).lower()
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column.lower() not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def upgrade(conn: sqlite3.Connection) -> None:
    """Add homepage section ordering on merchant_sites and ordering/promo fields on skus."""
    _add_column_if_missing(
        conn, "merchant_sites", "section_order_json", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "skus", "site_sort_order", "INTEGER NOT NULL DEFAULT 0"
    )
    _add_column_if_missing(
        conn, "skus", "promo_kind", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "skus", "promo_badge", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "skus", "promo_price_cents", "INTEGER DEFAULT NULL"
    )
