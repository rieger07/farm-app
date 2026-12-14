"""Canonical SQLite connection factory shared by Homestead Planner and Iron Ledger."""

from __future__ import annotations

from contextvars import ContextVar, Token
import os
from pathlib import Path
import sqlite3

_ACTIVE_DB_PATH: ContextVar[str | None] = ContextVar("active_db_path", default=None)
_DEMO_MODE: ContextVar[bool] = ContextVar("demo_mode", default=False)


def get_primary_db_path() -> str:
    """Return the configured primary (production) SQLite database path."""
    return os.environ.get("FARM_DB_PATH", os.path.join("data", "homestead.db"))


def get_demo_db_path() -> str:
    """Return the isolated demo SQLite database path alongside the primary DB (or /tmp if unwritable)."""
    explicit = os.environ.get("DEMO_DB_PATH", "").strip()
    if explicit:
        return explicit
    primary = Path(get_primary_db_path())
    suffix = primary.suffix or ".db"
    demo_name = f"{primary.stem}_demo{suffix}"
    if primary.parent.exists() and not os.access(primary.parent, os.W_OK):
        return str(Path("/tmp") / demo_name)
    return str(primary.with_name(demo_name))


def get_db_path() -> str:
    """Return the active request-scoped SQLite path (demo override or primary DB)."""
    override = _ACTIVE_DB_PATH.get()
    return override if override else get_primary_db_path()


def is_demo_request() -> bool:
    """Return True when the current execution context is serving demo mode."""
    return bool(_DEMO_MODE.get())


def set_request_db_context(
    db_path: str | None, demo_mode: bool = False
) -> tuple[Token, Token]:
    """Bind the active DB path and demo flag for the current async/thread context."""
    return _ACTIVE_DB_PATH.set(db_path), _DEMO_MODE.set(bool(demo_mode))


def reset_request_db_context(tokens: tuple[Token, Token]) -> None:
    """Restore previous request DB path and demo flag from ``ContextVar`` tokens."""
    path_tok, demo_tok = tokens
    _ACTIVE_DB_PATH.reset(path_tok)
    _DEMO_MODE.reset(demo_tok)


def get_connection(*, isolation_level: str | None = "") -> sqlite3.Connection:
    """Open a configured SQLite connection with foreign keys and busy_timeout enabled."""
    from shared.runtime_mode import is_readonly_mode

    db_path = get_db_path()
    readonly = is_readonly_mode() and not is_demo_request()
    db_dir = os.path.dirname(db_path)
    if db_dir and not readonly:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10, isolation_level=isolation_level)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    if readonly:
        conn.execute("PRAGMA query_only = ON")
    return conn
