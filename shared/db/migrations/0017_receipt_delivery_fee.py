"""Add delivery_fee column to feed logs and farm expenses for landed cost tracking."""

from __future__ import annotations

import sqlite3

VERSION = 17
NAME = "receipt_delivery_fee"


def _ensure_column(
    conn: sqlite3.Connection,
    table: str,
    col_name: str,
    col_type: str,
) -> None:
    existing = {
        row["name"]
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if col_name not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")


def upgrade(conn: sqlite3.Connection) -> None:
    """Add prorated delivery_fee column across receipt-backed feed and expense tables."""
    for table in (
        "batch_feed_logs",
        "layer_feed_logs",
        "herd_feed_logs",
        "farm_expenses",
    ):
        _ensure_column(conn, table, "delivery_fee", "REAL NOT NULL DEFAULT 0.0")
