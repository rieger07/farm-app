"""Create animal health, withdrawal hold, and breeding events table."""

from __future__ import annotations

import sqlite3

VERSION = 19
NAME = "animal_health_and_breeding_events"


def upgrade(conn: sqlite3.Connection) -> None:
    """Create animal_health_events table and lookup indexes."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS animal_health_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            event_date TEXT NOT NULL,
            event_type TEXT NOT NULL DEFAULT 'medication',
            target_scope TEXT NOT NULL DEFAULT 'batch',
            batch_id INTEGER,
            herd_id INTEGER,
            animal_id INTEGER,
            sire_animal_id INTEGER,
            layer_species TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            dosage TEXT NOT NULL DEFAULT '',
            meat_withdrawal_days INTEGER NOT NULL DEFAULT 0,
            meat_clear_date TEXT NOT NULL DEFAULT '',
            egg_milk_withdrawal_days INTEGER NOT NULL DEFAULT 0,
            egg_milk_clear_date TEXT NOT NULL DEFAULT '',
            gestation_days INTEGER NOT NULL DEFAULT 0,
            due_date TEXT NOT NULL DEFAULT '',
            completed INTEGER NOT NULL DEFAULT 0,
            vet_or_administered_by TEXT NOT NULL DEFAULT '',
            cost REAL NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_animal_health_user_date ON animal_health_events(user_id, event_date)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_animal_health_batch ON animal_health_events(batch_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_animal_health_herd ON animal_health_events(herd_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_animal_health_animal ON animal_health_events(animal_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_animal_health_due ON animal_health_events(user_id, due_date)"
    )
