"""Add merchant farm website config, media, inquiries, and public market schedule fields."""

from __future__ import annotations

import sqlite3

VERSION = 23
NAME = "merchant_sites"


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
    """Create merchant_sites, merchant_site_media, merchant_site_inquiries, and marketplace flags."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS merchant_sites (
            merchant_id INTEGER PRIMARY KEY,
            site_enabled INTEGER NOT NULL DEFAULT 0,
            theme_key TEXT NOT NULL DEFAULT 'meadow',
            display_name TEXT NOT NULL DEFAULT '',
            tagline TEXT NOT NULL DEFAULT '',
            about_title TEXT NOT NULL DEFAULT 'About Our Farm',
            about_body TEXT NOT NULL DEFAULT '',
            highlights_json TEXT NOT NULL DEFAULT '[]',
            announcement_text TEXT NOT NULL DEFAULT '',
            announcement_url TEXT NOT NULL DEFAULT '',
            show_shop_preview INTEGER NOT NULL DEFAULT 1,
            show_markets INTEGER NOT NULL DEFAULT 1,
            farm_address TEXT NOT NULL DEFAULT '',
            farm_hours TEXT NOT NULL DEFAULT '',
            maps_url TEXT NOT NULL DEFAULT '',
            contact_email TEXT NOT NULL DEFAULT '',
            contact_phone TEXT NOT NULL DEFAULT '',
            contact_form_enabled INTEGER NOT NULL DEFAULT 1,
            social_instagram TEXT NOT NULL DEFAULT '',
            social_facebook TEXT NOT NULL DEFAULT '',
            faq_json TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS merchant_site_media (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL,
            slot TEXT NOT NULL,
            caption TEXT NOT NULL DEFAULT '',
            sort_order INTEGER NOT NULL DEFAULT 0,
            content_type TEXT NOT NULL,
            data BLOB NOT NULL,
            version TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_merchant_site_media_slot"
        " ON merchant_site_media(merchant_id, slot, sort_order)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS merchant_site_inquiries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL,
            sender_name TEXT NOT NULL,
            sender_email TEXT NOT NULL,
            sender_phone TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'new',
            client_ip TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_merchant_site_inquiries_status"
        " ON merchant_site_inquiries(merchant_id, status, created_at)"
    )

    _add_column_if_missing(conn, "marketplaces", "show_on_site", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(conn, "marketplaces", "public_schedule", "TEXT NOT NULL DEFAULT ''")
