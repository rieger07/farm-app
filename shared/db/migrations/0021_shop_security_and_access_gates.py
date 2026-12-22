"""Add Farm Stand access gate, open-hold cap, and auto-expiry columns."""

from __future__ import annotations

import sqlite3

VERSION = 21
NAME = "shop_security_and_access_gates"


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
    """Add storefront security gate and hold-expiry columns and index."""
    _add_column_if_missing(
        conn, "merchants", "shop_access_mode", "TEXT NOT NULL DEFAULT 'open'"
    )
    _add_column_if_missing(
        conn, "merchants", "shop_access_pin", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "merchants", "shop_max_open_holds", "INTEGER NOT NULL DEFAULT 3"
    )
    _add_column_if_missing(
        conn, "merchants", "shop_hold_expiry_hours", "INTEGER NOT NULL DEFAULT 24"
    )

    _add_column_if_missing(conn, "shop_orders", "client_ip", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(conn, "shop_orders", "expires_at", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(
        conn, "shop_orders", "cancel_reason", "TEXT NOT NULL DEFAULT ''"
    )

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_shop_orders_expiry"
        " ON shop_orders(merchant_id, status, expires_at)"
    )
