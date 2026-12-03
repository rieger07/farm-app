"""Add breeding herd, dam, and sire lineage foreign keys to batches and backfill note-linked litters."""

from __future__ import annotations

import sqlite3

VERSION = 11
NAME = "batch_herd_lineage"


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
    """Add source_herd_id, dam_animal_id, sire_animal_id to batches and auto-backfill From <Herd> batches."""
    _add_column_if_missing(conn, "batches", "source_herd_id", "INTEGER")
    _add_column_if_missing(conn, "batches", "dam_animal_id", "INTEGER")
    _add_column_if_missing(conn, "batches", "sire_animal_id", "INTEGER")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_batches_source_herd ON batches(source_herd_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_batches_dam_animal ON batches(dam_animal_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_batches_sire_animal ON batches(sire_animal_id)"
    )

    herd_rows = conn.execute(
        "SELECT id, user_id, name FROM herds ORDER BY length(name) DESC, id ASC"
    ).fetchall()
    if not herd_rows:
        return

    herds_by_user: dict[int, list[tuple[int, str]]] = {}
    for hr in herd_rows:
        hname = str(hr["name"] or "").strip().lower()
        if hr["user_id"] is not None and hname:
            herds_by_user.setdefault(int(hr["user_id"]), []).append((int(hr["id"]), hname))

    batch_rows = conn.execute(
        "SELECT id, user_id, notes FROM batches"
        " WHERE source_herd_id IS NULL AND COALESCE(notes, '') != ''"
    ).fetchall()
    for br in batch_rows:
        if br["user_id"] is None:
            continue
        uid = int(br["user_id"])
        note_low = str(br["notes"] or "").strip().lower()
        if not note_low.startswith("from "):
            continue
        for hid, hname in herds_by_user.get(uid, ()):
            prefix = f"from {hname}"
            if not note_low.startswith(prefix):
                continue
            rest = note_low[len(prefix):]
            if not rest or not rest[0].isalnum():
                conn.execute(
                    "UPDATE batches SET source_herd_id = ? WHERE id = ?",
                    (hid, int(br["id"])),
                )
                break
