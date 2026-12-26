"""Add merchant site polish/moderation columns, drop-alert subscribers, and daily stats tables."""

from __future__ import annotations

import sqlite3

VERSION = 27
NAME = "merchant_site_polish_and_growth"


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
    """Add Phase 2-4 merchant_sites columns, subscriber list, and daily stats tables."""
    _add_column_if_missing(
        conn, "merchant_sites", "preview_limit", "INTEGER NOT NULL DEFAULT 12"
    )
    _add_column_if_missing(
        conn, "merchant_sites", "show_homestead_drops", "INTEGER NOT NULL DEFAULT 1"
    )
    _add_column_if_missing(
        conn, "merchant_sites", "suspended_at", "TEXT NOT NULL DEFAULT ''"
    )
    _add_column_if_missing(
        conn, "merchant_sites", "suspended_reason", "TEXT NOT NULL DEFAULT ''"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS merchant_site_subscribers (
            id INTEGER PRIMARY KEY,
            merchant_id INTEGER NOT NULL,
            email TEXT NOT NULL,
            name TEXT NOT NULL DEFAULT '',
            unsubscribe_token TEXT NOT NULL,
            created_at TEXT NOT NULL,
            unsubscribed_at TEXT NOT NULL DEFAULT '',
            UNIQUE(merchant_id, email),
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_merchant_site_subscribers_active"
        " ON merchant_site_subscribers(merchant_id, unsubscribed_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS merchant_site_daily_stats (
            merchant_id INTEGER NOT NULL,
            stat_date TEXT NOT NULL,
            site_views INTEGER NOT NULL DEFAULT 0,
            shop_clicks INTEGER NOT NULL DEFAULT 0,
            contact_submits INTEGER NOT NULL DEFAULT 0,
            drop_signups INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (merchant_id, stat_date),
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )
