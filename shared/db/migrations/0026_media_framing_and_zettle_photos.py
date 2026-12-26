"""Add framing metadata, byte sizes, and Zettle photo override columns for media."""

from __future__ import annotations

import sqlite3

VERSION = 26
NAME = "media_framing_and_zettle_photos"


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
    """Add framing, byte_size, and Zettle sync columns to sku_photos and merchant_site_media."""
    _add_column_if_missing(conn, "sku_photos", "focal_x", "REAL NOT NULL DEFAULT 50")
    _add_column_if_missing(conn, "sku_photos", "focal_y", "REAL NOT NULL DEFAULT 50")
    _add_column_if_missing(
        conn, "sku_photos", "fit_mode", "TEXT NOT NULL DEFAULT 'cover'"
    )
    _add_column_if_missing(
        conn, "sku_photos", "local_override", "INTEGER NOT NULL DEFAULT 1"
    )
    _add_column_if_missing(
        conn, "sku_photos", "source_url", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "sku_photos", "byte_size", "INTEGER NOT NULL DEFAULT 0"
    )
    conn.execute(
        "UPDATE sku_photos SET byte_size = length(data)"
        " WHERE byte_size = 0 AND data IS NOT NULL"
    )

    _add_column_if_missing(
        conn, "merchant_site_media", "focal_x", "REAL NOT NULL DEFAULT 50"
    )
    _add_column_if_missing(
        conn, "merchant_site_media", "focal_y", "REAL NOT NULL DEFAULT 50"
    )
    _add_column_if_missing(
        conn, "merchant_site_media", "fit_mode", "TEXT NOT NULL DEFAULT 'cover'"
    )
    _add_column_if_missing(
        conn, "merchant_site_media", "alt_text", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "merchant_site_media", "byte_size", "INTEGER NOT NULL DEFAULT 0"
    )
    conn.execute(
        "UPDATE merchant_site_media SET byte_size = length(data)"
        " WHERE byte_size = 0 AND data IS NOT NULL"
    )
