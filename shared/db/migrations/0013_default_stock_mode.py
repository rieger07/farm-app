"""Add default_stock_mode preference column to merchants."""

from __future__ import annotations

import sqlite3

VERSION = 13
NAME = "default_stock_mode"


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
    """Allow each workspace to choose its default Inventory stock update action."""
    _add_column_if_missing(
        conn,
        "merchants",
        "default_stock_mode",
        "TEXT NOT NULL DEFAULT 'restock'",
    )
