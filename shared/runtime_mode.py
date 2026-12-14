"""Shared runtime mode control (primary, readonly, drain), health telemetry, and peer fencing."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import urllib.request

from shared.db.connection import get_primary_db_path, is_demo_request

VALID_MODES = frozenset({"primary", "readonly", "drain"})
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_BYPASS_EXACT = frozenset({"/healthz", "/readyz", "/sw.js", "/manifest.webmanifest", "/favicon.ico"})
_BYPASS_PREFIXES = ("/static/", "/shared-static/", "/assets/", "/demo")

_START_TIME = time.monotonic()
_IN_FLIGHT_LOCK = threading.Lock()
_IN_FLIGHT = 0

_FENCE_CACHE_LOCK = threading.Lock()
_FENCE_CACHE: tuple[float, bool] = (0.0, False)
_FENCE_CACHE_TTL_SECONDS = 10.0


def _mode_file_path() -> Path:
    explicit = os.environ.get("APP_MODE_FILE", "").strip()
    if explicit:
        return Path(explicit)
    return Path(get_primary_db_path()).parent / ".runtime_mode"


def _replica_stamp_path() -> Path:
    explicit = os.environ.get("REPLICA_STAMP_FILE", "").strip()
    if explicit:
        return Path(explicit)
    return Path(get_primary_db_path()).parent / ".replica_synced_at"


def get_runtime_mode() -> str:
    """Return active runtime mode: 'primary', 'readonly', or 'drain'.

    Reads the dynamic mode file first (allowing zero-restart hot switches),
    then falls back to the APP_MODE environment variable, defaulting to 'primary'.
    """
    mode_file = _mode_file_path()
    try:
        if mode_file.is_file():
            raw = mode_file.read_text(encoding="utf-8").strip().lower()
            if raw in VALID_MODES:
                return raw
    except OSError:
        pass
    env_mode = os.environ.get("APP_MODE", "primary").strip().lower()
    return env_mode if env_mode in VALID_MODES else "primary"


def get_node_id() -> str:
    """Return the configured node identifier (e.g. 'vps', 'nas')."""
    return os.environ.get("APP_NODE_ID", "local").strip() or "local"


def is_primary_mode() -> bool:
    return get_runtime_mode() == "primary"


def is_readonly_mode() -> bool:
    return get_runtime_mode() == "readonly"


def is_drain_mode() -> bool:
    return get_runtime_mode() == "drain"


def get_in_flight_requests() -> int:
    with _IN_FLIGHT_LOCK:
        return _IN_FLIGHT


def get_replica_lag_seconds() -> int | None:
    """Return seconds elapsed since the last standby DB restore, if stamped."""
    stamp_path = _replica_stamp_path()
    try:
        if not stamp_path.is_file():
            return None
        raw = stamp_path.read_text(encoding="utf-8").strip()
        if not raw:
            return None
        try:
            ts = float(raw)
        except ValueError:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
        return max(0, int(time.time() - ts))
    except Exception:
        return None


def is_fenced_by_peer() -> bool:
    """Check optional FENCE_CHECK_URL to see if the peer node has been promoted to primary.

    Fails open (returns False) if unset or unreachable so a standby outage never
    halts normal primary background workers.
    """
    url = os.environ.get("FENCE_CHECK_URL", "").strip()
    if not url:
        return False
    now = time.monotonic()
    with _FENCE_CACHE_LOCK:
        cached_at, cached_val = _FENCE_CACHE
        if (now - cached_at) < _FENCE_CACHE_TTL_SECONDS:
            return cached_val
    fenced = False
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                fenced = bool(data.get("fenced") or data.get("nas_mode") == "primary")
    except Exception:
        fenced = False
    with _FENCE_CACHE_LOCK:
        _FENCE_CACHE = (now, fenced)
    return fenced


def _compute_db_fingerprint(conn: sqlite3.Connection) -> str:
    """Compute a fast, zero-PII logical fingerprint across all tables (identical across WAL and DELETE modes)."""
    h = hashlib.sha256()
    tables = [
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    for tbl in tables:
        safe_tbl = tbl.replace('"', '""')
        try:
            cnt, max_rid = conn.execute(
                f'SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM "{safe_tbl}"'
            ).fetchone()
        except sqlite3.OperationalError:
            cnt = conn.execute(f'SELECT COUNT(*) FROM "{safe_tbl}"').fetchone()[0]
            max_rid = 0
        h.update(f"{tbl}:{cnt}:{max_rid}\n".encode("utf-8"))
    return h.hexdigest()[:12]


def _probe_db() -> tuple[bool, int | None, str | None, str | None, str | None]:
    """Verify the primary SQLite database is readable and return (ok, schema_version, mtime_utc, fingerprint, error)."""
    db_path = Path(get_primary_db_path())
    mtime_utc: str | None = None
    try:
        if db_path.exists():
            mtime_utc = (
                datetime.fromtimestamp(db_path.stat().st_mtime, tz=timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
    except OSError:
        pass

    conn: sqlite3.Connection | None = None
    try:
        uri = f"file:{db_path}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        conn.execute("SELECT 1").fetchone()
        version: int | None = None
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if row:
            v_row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            if v_row and v_row[0] is not None:
                version = int(v_row[0])
        fingerprint = _compute_db_fingerprint(conn)
        return True, version, mtime_utc, fingerprint, None
    except Exception as exc:
        return False, None, mtime_utc, None, str(exc)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def build_health_payload(service: str) -> tuple[dict, int]:
    """Build liveness payload and HTTP status code for /healthz."""
    mode = get_runtime_mode()
    db_ok, schema_version, db_mtime_utc, db_fingerprint, db_error = _probe_db()
    payload: dict = {
        "ok": db_ok,
        "status": "ok" if db_ok else "error",
        "service": service,
        "node_id": get_node_id(),
        "mode": mode,
        "db_ok": db_ok,
        "db_schema_version": schema_version,
        "db_mtime_utc": db_mtime_utc,
        "db_fingerprint": db_fingerprint,
        "replica_lag_seconds": get_replica_lag_seconds(),
        "in_flight": get_in_flight_requests(),
        "uptime_seconds": int(time.monotonic() - _START_TIME),
    }
    if db_error:
        payload["db_error"] = db_error
    return payload, (200 if db_ok else 503)


def build_ready_payload(service: str) -> tuple[dict, int]:
    """Build readiness payload and HTTP status code for /readyz.

    Returns 200 in 'primary' or 'readonly' when DB is readable, and 503 in 'drain'
    mode or on DB failure.
    """
    payload, health_code = build_health_payload(service)
    ready = health_code == 200 and payload["mode"] != "drain"
    payload["ready"] = ready
    if not ready:
        payload["status"] = "draining" if payload["mode"] == "drain" else "not_ready"
    return payload, (200 if ready else 503)


def _safe_referer_path(headers: dict[bytes, bytes], fallback: str) -> str:
    raw = headers.get(b"referer", b"").decode("latin-1", errors="ignore").strip()
    if not raw:
        return fallback
    parts = urlsplit(raw)
    path = parts.path or fallback
    if not path.startswith("/") or path.startswith("//") or "\\" in path:
        return fallback
    return urlunsplit(("", "", path, parts.query, ""))


def _with_mode_msg(target: str, message: str) -> str:
    parts = urlsplit(target)
    params = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k != "mode_msg"
    ]
    params.append(("mode_msg", message))
    return urlunsplit(("", "", parts.path or "/", urlencode(params), ""))


class RuntimeModeMiddleware:
    """Pure ASGI middleware enforcing readonly/drain write blocks and tracking in-flight requests."""

    def __init__(self, app, *, redirect_fallback: str = "/"):
        self.app = app
        self.redirect_fallback = redirect_fallback

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path: str = scope.get("path", "") or "/"
        method: str = (scope.get("method", "GET") or "GET").upper()
        mode = get_runtime_mode()
        node_id = get_node_id()

        is_health = path in ("/healthz", "/readyz")
        is_bypass = path in _BYPASS_EXACT or any(path.startswith(p) for p in _BYPASS_PREFIXES)

        if not is_bypass and not is_demo_request() and mode in ("readonly", "drain") and method in _MUTATING_METHODS:
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            accept = headers.get(b"accept", b"").decode("latin-1", errors="ignore").lower()
            is_api = (
                path.startswith("/api/")
                or path.startswith("/webhooks/")
                or "application/json" in accept
            )
            msg = (
                "System is in Read-Only failover mode. Changes are temporarily paused."
                if mode == "readonly"
                else "Node is draining for maintenance. Please retry shortly."
            )
            if is_api:
                body = json.dumps(
                    {
                        "error": "readonly_mode" if mode == "readonly" else "draining",
                        "mode": mode,
                        "node_id": node_id,
                        "detail": msg,
                    }
                ).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 503,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("ascii")),
                            (b"retry-after", b"30"),
                            (b"x-runtime-mode", mode.encode("ascii")),
                            (b"x-node-id", node_id.encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return

            target = _with_mode_msg(_safe_referer_path(headers, self.redirect_fallback), msg)
            await send(
                {
                    "type": "http.response.start",
                    "status": 303,
                    "headers": [
                        (b"location", target.encode("utf-8")),
                        (b"x-runtime-mode", mode.encode("ascii")),
                        (b"x-node-id", node_id.encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                hdrs = list(message.get("headers", []))
                hdrs.append((b"x-runtime-mode", mode.encode("ascii")))
                hdrs.append((b"x-node-id", node_id.encode("ascii")))
                message = {**message, "headers": hdrs}
            await send(message)

        if is_health:
            await self.app(scope, receive, send_with_headers)
            return

        global _IN_FLIGHT
        with _IN_FLIGHT_LOCK:
            _IN_FLIGHT += 1
        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            with _IN_FLIGHT_LOCK:
                _IN_FLIGHT = max(0, _IN_FLIGHT - 1)
