"""Add hero_style layout choice column to merchant_sites."""

from __future__ import annotations

import sqlite3

VERSION = 24
NAME = "merchant_site_hero_style"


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
    """Add merchant_sites.hero_style defaulting to 'banner'."""
    _add_column_if_missing(
        conn, "merchant_sites", "hero_style", "TEXT NOT NULL DEFAULT 'banner'"
    )
