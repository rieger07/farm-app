"""Add historic_incomplete flag to batches for feed-only / partial legacy cohorts."""

from __future__ import annotations

import sqlite3

VERSION = 10
NAME = "historic_incomplete_batches"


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
    """Add historic_incomplete column to batches safely for live DB upgrades."""
    _add_column_if_missing(
        conn, "batches", "historic_incomplete", "INTEGER NOT NULL DEFAULT 0"
    )
