"""Add sku_component_items table and stock_ledger.parent_ledger_id for combination product builds."""

from __future__ import annotations

import sqlite3

VERSION = 25
NAME = "sku_component_builds"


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
    """Create SKU component recipe table and link assembly stock deductions to parent restocks."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS sku_component_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            merchant_id INTEGER NOT NULL,
            sku_id INTEGER NOT NULL,
            component_sku_id INTEGER NOT NULL,
            quantity REAL NOT NULL,
            FOREIGN KEY (merchant_id) REFERENCES merchants(id) ON DELETE CASCADE,
            FOREIGN KEY (sku_id) REFERENCES skus(id) ON DELETE CASCADE,
            FOREIGN KEY (component_sku_id) REFERENCES skus(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sku_comp_sku"
        " ON sku_component_items(merchant_id, sku_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sku_comp_child"
        " ON sku_component_items(merchant_id, component_sku_id)"
    )
    _add_column_if_missing(
        conn,
        "stock_ledger",
        "parent_ledger_id",
        "INTEGER REFERENCES stock_ledger(id) ON DELETE CASCADE",
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_parent"
        " ON stock_ledger(parent_ledger_id) WHERE parent_ledger_id IS NOT NULL"
    )
