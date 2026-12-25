"""Shared public live-demo orchestration, physical DB isolation, and ASGI safety guardrails."""

from __future__ import annotations

import asyncio
from datetime import datetime
import fcntl
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from urllib.parse import quote_plus

from shared.db import (
    get_connection,
    get_demo_db_path,
    is_demo_request,
    list_migrations,
    migrate,
    reset_request_db_context,
    set_request_db_context,
)
from shared.demo_seed import DEMO_USERNAME, seed_demo_database

HOMESTEAD_DEMO_COOKIE = "homestead_demo"
INVENTORY_DEMO_COOKIE = "inv_demo"
DEMO_SESSION_MAX_AGE = 7 * 86400

_BYPASS_EXACT = frozenset(
    {
        "/healthz",
        "/readyz",
        "/sw.js",
        "/manifest.webmanifest",
        "/favicon.ico",
        "/demo",
        "/demo/exit",
        "/home",
        "/privacy",
        "/terms",
        "/login",
        "/register",
        "/logout",
        "/signup",
        "/signup/checkout",
        "/onboarding/complete",
        "/api/contact",
        "/webhooks/stripe",
    }
)
_BYPASS_PREFIXES = ("/static/", "/shared-static/", "/assets/", "/invite/")
_PUBLIC_SLUG_PREFIXES = (
    "/pick/",
    "/api/pick/",
    "/reserve/",
    "/api/reserve/",
    "/shop/",
    "/api/shop/",
    "/f/",
    "/api/site/",
)

# (methods_or_None, match_type 'exact'|'prefix', path, redirect_target, user_message)
BlockedRule = tuple[frozenset[str] | None, str, str, str, str]

HOMESTEAD_BLOCKED_RULES: tuple[BlockedRule, ...] = (
    (
        None,
        "prefix",
        "/api/receipts/parse",
        "/financials",
        "AI receipt OCR is disabled in Demo Mode.",
    ),
    (
        None,
        "prefix",
        "/settings/google-drive",
        "/settings",
        "Google Drive receipt integration is disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/settings/ntfy",
        "/settings",
        "Push notification delivery is disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/settings/restore",
        "/settings",
        "JSON backup restore is disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/settings/password",
        "/settings",
        "Account password changes are disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/settings/members",
        "/settings",
        "Workspace member changes are disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/settings/merchant",
        "/settings",
        "Workspace creation and renaming are disabled in Demo Mode.",
    ),
    (
        None,
        "prefix",
        "/settings/admin",
        "/settings",
        "Platform administration is disabled in Demo Mode.",
    ),
)

INVENTORY_BLOCKED_RULES: tuple[BlockedRule, ...] = (
    (
        None,
        "prefix",
        "/zettle",
        "/settings",
        "Zettle POS integration is disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/market-day/sync",
        "/market-day",
        "Zettle sync is disabled in Demo Mode.",
    ),
    (
        None,
        "prefix",
        "/billing",
        "/inventory",
        "Billing management is disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/settings/members",
        "/settings",
        "Team member changes are disabled in Demo Mode.",
    ),
    (
        frozenset({"POST"}),
        "prefix",
        "/settings/merchant/rename",
        "/settings",
        "Workspace renaming is disabled in Demo Mode.",
    ),
    (
        None,
        "prefix",
        "/admin",
        "/inventory",
        "Platform admin is disabled in Demo Mode.",
    ),
)

# path -> (seeded_utc_epoch, checked_monotonic, file_stamp)
_FRESH_CACHE: dict[str, tuple[float, float, tuple[int, int]]] = {}
_CACHE_TTL_SECONDS = 2.0
_DEMO_FINGERPRINT: tuple[int, str] | None = None


def _expected_demo_fingerprint() -> tuple[int, str]:
    """Return (latest_migration_version, short_seed_sha256) for current app code."""
    global _DEMO_FINGERPRINT
    if _DEMO_FINGERPRINT is None:
        schema_ver = max((v for v, _, _ in list_migrations()), default=0)
        seed_hash = hashlib.sha256(
            Path(__file__).with_name("demo_seed.py").read_bytes()
        ).hexdigest()[:16]
        _DEMO_FINGERPRINT = (schema_ver, seed_hash)
    return _DEMO_FINGERPRINT


def is_demo_enabled() -> bool:
    return os.environ.get("DEMO_ENABLED", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def demo_reset_hours() -> int:
    try:
        return max(1, int(os.environ.get("DEMO_RESET_HOURS", "4") or "4"))
    except ValueError:
        return 4


def demo_reset_cooldown_seconds() -> int:
    try:
        return max(0, int(os.environ.get("DEMO_RESET_COOLDOWN_SECONDS", "60") or "60"))
    except ValueError:
        return 60


def homestead_demo_url() -> str:
    return (
        os.environ.get("HOMESTEAD_DEMO_URL", "https://farm.ironcladsystems.dev/demo")
        .strip()
        or "https://farm.ironcladsystems.dev/demo"
    )


def iron_ledger_demo_url() -> str:
    return (
        os.environ.get("IRON_LEDGER_DEMO_URL", "https://ledger.ironcladsystems.dev/demo")
        .strip()
        or "https://ledger.ironcladsystems.dev/demo"
    )


def clear_demo_cache() -> None:
    _FRESH_CACHE.clear()


def _db_file_stamp(demo_path: str) -> tuple[int, int]:
    """Return mtime nanoseconds for main DB and WAL sidecar to detect external updates."""
    p = Path(demo_path)
    m_main = p.stat().st_mtime_ns if p.exists() else 0
    wal = Path(f"{demo_path}-wal")
    m_wal = wal.stat().st_mtime_ns if wal.exists() else 0
    return (m_main, m_wal)


def _read_demo_settings(demo_path: str) -> tuple[float | None, float | None, int, str]:
    """Read (seeded_utc_epoch, manual_reset_utc_epoch, schema_ver, seed_hash) from an existing demo DB."""
    if not os.path.exists(demo_path):
        return None, None, 0, ""
    conn = sqlite3.connect(demo_path, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT key, value FROM settings"
            " WHERE key IN ('demo_seeded_at', 'demo_manual_reset_at', 'demo_seed_hash')"
        ).fetchall()
        vals = {str(r["key"]): str(r["value"]) for r in rows}
        ver_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS max_ver FROM schema_migrations"
        ).fetchone()
        max_ver = int(ver_row["max_ver"] or 0) if ver_row else 0
    except sqlite3.Error:
        return None, None, 0, ""
    finally:
        conn.close()

    def _parse_ts(raw: str | None) -> float | None:
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.replace("Z", "")).timestamp()
        except ValueError:
            return None

    return (
        _parse_ts(vals.get("demo_seeded_at")),
        _parse_ts(vals.get("demo_manual_reset_at")),
        max_ver,
        vals.get("demo_seed_hash", ""),
    )


def _is_fresh(demo_path: str, max_age_sec: int) -> bool:
    if not os.path.exists(demo_path):
        _FRESH_CACHE.pop(demo_path, None)
        return False
    now_mono = time.monotonic()
    stamp = _db_file_stamp(demo_path)
    cached = _FRESH_CACHE.get(demo_path)
    if cached is not None:
        seeded_ep, chk_mono, chk_stamp = cached
        if chk_stamp == stamp and (now_mono - chk_mono) < _CACHE_TTL_SECONDS:
            return (datetime.utcnow().timestamp() - seeded_ep) < max_age_sec

    expected_ver, expected_hash = _expected_demo_fingerprint()
    seeded_ep, _, db_ver, db_hash = _read_demo_settings(demo_path)
    if seeded_ep is None or db_ver < expected_ver or db_hash != expected_hash:
        _FRESH_CACHE.pop(demo_path, None)
        return False
    _FRESH_CACHE[demo_path] = (seeded_ep, now_mono, stamp)
    return (datetime.utcnow().timestamp() - seeded_ep) < max_age_sec


def _remove_db_with_sidecars(path_str: str) -> None:
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{path_str}{suffix}")
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _rebuild_demo_db_locked(demo_path: str, *, manual_reset: bool) -> None:
    demo_file = Path(demo_path)
    demo_file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(demo_file.parent), prefix=".demo_seed_", suffix=".db"
    )
    os.close(fd)
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        tokens = set_request_db_context(tmp_path, demo_mode=True)
        try:
            migrate()
        finally:
            reset_request_db_context(tokens)

        src_conn = sqlite3.connect(tmp_path, timeout=15)
        src_conn.row_factory = sqlite3.Row
        src_conn.execute("PRAGMA foreign_keys = ON")
        seed_demo_database(src_conn)
        _, expected_hash = _expected_demo_fingerprint()
        src_conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('demo_seed_hash', ?)",
            (expected_hash,),
        )
        if manual_reset:
            src_conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('demo_manual_reset_at', ?)",
                (datetime.utcnow().isoformat(timespec="seconds"),),
            )
        src_conn.commit()

        dst_conn = sqlite3.connect(demo_path, timeout=15)
        dst_conn.execute("PRAGMA busy_timeout = 10000")
        dst_conn.execute("PRAGMA journal_mode = WAL")
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        dst_conn.commit()
    finally:
        if src_conn is not None:
            src_conn.close()
        if dst_conn is not None:
            dst_conn.close()
        _remove_db_with_sidecars(tmp_path)

    seeded_ep, _, _, _ = _read_demo_settings(demo_path)
    if seeded_ep is not None:
        _FRESH_CACHE[demo_path] = (seeded_ep, time.monotonic(), _db_file_stamp(demo_path))
    else:
        _FRESH_CACHE.pop(demo_path, None)


def ensure_demo_db(
    force: bool = False, *, bypass_cooldown: bool = False
) -> tuple[bool, str]:
    """Ensure the isolated demo DB exists and is fresh; returns ``(did_reset, status)``."""
    demo_path = get_demo_db_path()
    max_age_sec = demo_reset_hours() * 3600
    if not force and _is_fresh(demo_path, max_age_sec):
        return False, "fresh"

    demo_file = Path(demo_path)
    demo_file.parent.mkdir(parents=True, exist_ok=True)
    lock_path = f"{demo_path}.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if not force:
                if _is_fresh(demo_path, max_age_sec):
                    return False, "fresh"
                _rebuild_demo_db_locked(demo_path, manual_reset=False)
                return True, "seeded"

            cooldown = demo_reset_cooldown_seconds()
            if not bypass_cooldown and cooldown > 0 and os.path.exists(demo_path):
                _, last_manual, _, _ = _read_demo_settings(demo_path)
                if last_manual is not None:
                    elapsed = datetime.utcnow().timestamp() - last_manual
                    if 0 <= elapsed < cooldown:
                        wait_s = max(1, int(cooldown - elapsed))
                        return False, f"cooldown:{wait_s}"

            _rebuild_demo_db_locked(demo_path, manual_reset=True)
            return True, "reset"
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def get_demo_user() -> dict | None:
    """Return the canonical demo owner user from the active demo database."""
    if not is_demo_request():
        return None
    with get_connection() as conn:
        row = conn.execute(
            "SELECT id, username, display_name, is_admin, created_at"
            " FROM users WHERE username = ? COLLATE NOCASE",
            (DEMO_USERNAME,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": int(row["id"]),
            "username": str(row["username"]),
            "display_name": str(row["display_name"]),
            "is_admin": False,
            "created_at": str(row["created_at"]),
        }


def _parse_cookies(scope: dict) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for k, v in scope.get("headers") or ():
        if k.lower() == b"cookie":
            raw = v.decode("latin-1", errors="ignore")
            for part in raw.split(";"):
                if "=" in part:
                    ck, _, cv = part.partition("=")
                    cookies[ck.strip()] = cv.strip()
    return cookies


def _should_bypass_demo(path: str) -> bool:
    if path in _BYPASS_EXACT:
        return True
    if any(path.startswith(pfx) for pfx in _BYPASS_PREFIXES):
        return True
    for pfx in _PUBLIC_SLUG_PREFIXES:
        if path.startswith(pfx):
            slug = path[len(pfx) :].split("/", 1)[0]
            return not slug.startswith("demo-")
    return False


def _match_blocked_rule(
    method: str, path: str, rules: tuple[BlockedRule, ...]
) -> BlockedRule | None:
    for methods, mtype, target, redir, msg in rules:
        if methods is not None and method not in methods:
            continue
        if (mtype == "exact" and path == target) or (
            mtype == "prefix" and (path == target or path.startswith(target + "/"))
        ):
            return (methods, mtype, target, redir, msg)
    return None


def _inject_demo_headers(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    filtered = [
        (k, v)
        for k, v in headers
        if k.lower() not in (b"x-demo-mode", b"x-robots-tag", b"cache-control")
    ]
    filtered.extend(
        [
            (b"x-demo-mode", b"1"),
            (b"x-robots-tag", b"noindex, nofollow"),
            (b"cache-control", b"no-store"),
        ]
    )
    return filtered


class DemoModeMiddleware:
    """Pure ASGI middleware routing demo-cookie traffic to an isolated, guarded demo DB."""

    def __init__(
        self,
        app,
        *,
        app_name: str,
        cookie_name: str,
        blocked_rules: tuple[BlockedRule, ...],
        redirect_fallback: str = "/",
    ) -> None:
        self.app = app
        self.app_name = app_name
        self.cookie_name = cookie_name
        self.blocked_rules = blocked_rules
        self.redirect_fallback = redirect_fallback

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or not is_demo_enabled():
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or "/"
        if _should_bypass_demo(path):
            await self.app(scope, receive, send)
            return

        cookies = _parse_cookies(scope)
        if cookies.get(self.cookie_name) != "1":
            await self.app(scope, receive, send)
            return

        method = (scope.get("method") or "GET").upper()
        await asyncio.to_thread(ensure_demo_db, False)

        blocked = _match_blocked_rule(method, path, self.blocked_rules)
        if blocked is not None:
            _, _, _, redir_base, block_msg = blocked
            if path.startswith("/api/"):
                body = f'{{"error":{_json_str(block_msg)},"demo_mode":true}}'.encode("utf-8")
                hdrs = _inject_demo_headers(
                    [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ]
                )
                await send({"type": "http.response.start", "status": 403, "headers": hdrs})
                await send({"type": "http.response.body", "body": body})
                return

            loc = f"{redir_base or self.redirect_fallback}?demo_msg={quote_plus(block_msg)}"
            hdrs = _inject_demo_headers(
                [(b"location", loc.encode("utf-8")), (b"content-length", b"0")]
            )
            await send({"type": "http.response.start", "status": 303, "headers": hdrs})
            await send({"type": "http.response.body", "body": b""})
            return

        tokens = set_request_db_context(get_demo_db_path(), demo_mode=True)

        async def _send_wrapper(message) -> None:
            if message.get("type") == "http.response.start":
                message["headers"] = _inject_demo_headers(list(message.get("headers") or ()))
            await send(message)

        try:
            await self.app(scope, receive, _send_wrapper)
        finally:
            reset_request_db_context(tokens)


def _json_str(val: str) -> str:
    import json

    return json.dumps(val)
