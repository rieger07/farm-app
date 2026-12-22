"""Add SKU product photo storage table and cache-busting version column."""

from __future__ import annotations

import sqlite3

VERSION = 22
NAME = "sku_photos"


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
    """Add skus.photo_version and sku_photos BLOB table (replicated by Litestream)."""
    _add_column_if_missing(conn, "skus", "photo_version", "TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sku_photos (
            sku_id INTEGER PRIMARY KEY,
            merchant_id INTEGER NOT NULL,
            content_type TEXT NOT NULL,
            data BLOB NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (sku_id) REFERENCES skus(id) ON DELETE CASCADE,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sku_photos_merchant ON sku_photos(merchant_id)"
    )
