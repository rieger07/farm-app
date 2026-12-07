"""Add timezone preference column to merchants."""

from __future__ import annotations

import sqlite3

VERSION = 16
NAME = "workspace_timezone"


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
    """Allow each workspace to store its IANA business timezone."""
    _add_column_if_missing(
        conn,
        "merchants",
        "timezone",
        "TEXT NOT NULL DEFAULT 'America/New_York'",
    )
