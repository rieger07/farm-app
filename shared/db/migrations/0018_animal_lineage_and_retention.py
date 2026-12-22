"""Add animal dam/sire lineage, source batch retention, purpose, and retained date to herd_animals."""

from __future__ import annotations

import sqlite3

VERSION = 18
NAME = "animal_lineage_and_retention"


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
    """Add lineage, retention, and purpose columns plus lookup indexes to herd_animals."""
    _add_column_if_missing(conn, "herd_animals", "dam_animal_id", "INTEGER")
    _add_column_if_missing(conn, "herd_animals", "sire_animal_id", "INTEGER")
    _add_column_if_missing(conn, "herd_animals", "dam_external_name", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(conn, "herd_animals", "sire_external_name", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(conn, "herd_animals", "source_batch_id", "INTEGER")
    _add_column_if_missing(conn, "herd_animals", "animal_purpose", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(conn, "herd_animals", "retained_date", "TEXT NOT NULL DEFAULT ''")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_herd_animals_dam ON herd_animals(dam_animal_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_herd_animals_sire ON herd_animals(sire_animal_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_herd_animals_source_batch ON herd_animals(source_batch_id)"
    )
