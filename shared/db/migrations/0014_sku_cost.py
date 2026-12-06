"""Add zettle_cost_cents and cost_override_cents columns to skus."""

from __future__ import annotations

import sqlite3

VERSION = 14
NAME = "sku_cost"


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
    """Store synced Zettle unit costs alongside optional manual overrides."""
    _add_column_if_missing(conn, "skus", "zettle_cost_cents", "INTEGER")
    _add_column_if_missing(conn, "skus", "cost_override_cents", "INTEGER")
