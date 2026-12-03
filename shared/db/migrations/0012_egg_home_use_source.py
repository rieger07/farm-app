"""Add home_source, home_packs, and linked Iron Ledger fields to egg_logs."""

from __future__ import annotations

import sqlite3

VERSION = 12
NAME = "egg_home_use_source"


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
    """Allow egg_logs rows to track loose vs. packed-carton home deductions."""
    _add_column_if_missing(conn, "egg_logs", "home_source", "TEXT NOT NULL DEFAULT 'loose'")
    _add_column_if_missing(conn, "egg_logs", "home_packs", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "egg_logs", "ledger_sku_id", "INTEGER")
    _add_column_if_missing(conn, "egg_logs", "ledger_entry_id", "INTEGER")
