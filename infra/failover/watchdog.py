"""NAS Failover Watchdog: two-path quorum check, Cloudflare DNS failover, and ntfy alerting.

Automatically switches Cloudflare proxied A records to the NAS in READ-ONLY mode when
the VPS fails consecutive direct and proxied readiness checks. Never auto-promotes NAS
to read-write, and never auto-fails back if NAS has been manually promoted to primary.
"""

from __future__ import annotations

from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import time
from urllib.parse import urlsplit
import urllib.request

from cf_dns import detect_public_ip, switch_dns_target

STATE_PATH = Path(os.environ.get("FAILOVER_STATE_FILE", "/state/failover_state.json"))
MODE_FILE = Path(os.environ.get("APP_MODE_FILE", "/app/data/.runtime_mode"))
POLL_SECONDS = int(os.environ.get("WATCHDOG_POLL_SECONDS", "15"))
FAIL_THRESHOLD = int(os.environ.get("WATCHDOG_FAIL_THRESHOLD", "4"))
RECOVER_THRESHOLD = int(os.environ.get("WATCHDOG_RECOVER_THRESHOLD", "12"))
AUTO_FAILBACK_READONLY = os.environ.get("AUTO_FAILBACK_READONLY", "0").strip() == "1"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _read_nas_mode() -> str:
    try:
        if MODE_FILE.is_file():
            val = MODE_FILE.read_text(encoding="utf-8").strip().lower()
            if val in ("primary", "readonly", "drain"):
                return val
    except OSError:
        pass
    return os.environ.get("APP_MODE", "readonly").strip().lower() or "readonly"


def _load_state() -> dict:
    try:
        if STATE_PATH.is_file():
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {
        "active_target": "vps",
        "consecutive_failures": 0,
        "consecutive_recoveries": 0,
        "last_check_utc": None,
        "last_switch_utc": None,
        "events": [],
    }


def _save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    state["events"] = state.get("events", [])[-50:]
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_PATH)


def _record_event(state: dict, kind: str, detail: str) -> None:
    state.setdefault("events", []).append(
        {"timestamp_utc": _utc_now(), "kind": kind, "detail": detail}
    )


def _notify_ntfy(title: str, message: str, priority: str = "high") -> None:
    url = os.environ.get("NTFY_URL", "").strip().rstrip("/")
    topic = os.environ.get("NTFY_TOPIC", "").strip().lstrip("/")
    if not url or not topic:
        return
    headers = {"Title": title, "Priority": priority}
    token = os.environ.get("NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"{url}/{topic}", data=message.encode("utf-8"), headers=headers, method="POST")
    try:
        urllib.request.urlopen(req, timeout=8).read()
    except Exception as exc:
        print(f"[watchdog] ntfy alert failed: {exc}", flush=True)


def _ping_deadmans_switch() -> None:
    hc_url = os.environ.get("HEALTHCHECKS_PING_URL", "").strip()
    if not hc_url:
        return
    try:
        urllib.request.urlopen(hc_url, timeout=6).read()
    except Exception:
        pass


def _http_ready(url: str, *, host_header: str = "", insecure_tls: bool = False) -> bool:
    if not url:
        return True
    headers = {"Accept": "application/json", "User-Agent": "farm-watchdog/1.0"}
    if host_header:
        headers["Host"] = host_header
    parts = urlsplit(url)
    if parts.scheme == "https" and host_header:
        ctx = ssl._create_unverified_context() if insecure_tls else ssl.create_default_context()
        port = parts.port or 443
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        conn = http.client.HTTPSConnection(parts.hostname or "", port, timeout=6, context=ctx)
        try:
            sock = socket.create_connection((parts.hostname or "", port), timeout=6)
            conn.sock = ctx.wrap_socket(sock, server_hostname=host_header)
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            resp.read()
            return resp.status == 200
        except Exception:
            return False
        finally:
            conn.close()
    ctx = ssl._create_unverified_context() if insecure_tls else None
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=6, context=ctx) as resp:
            return resp.status == 200
    except Exception:
        return False


def _nas_internet_healthy() -> bool:
    try:
        ip = detect_public_ip()
        return bool(ip)
    except Exception:
        return False


def _check_vps_two_path() -> tuple[bool, dict]:
    """Two-path quorum: VPS is considered down only if direct AND proxied checks fail."""
    direct_url = os.environ.get("VPS_DIRECT_READYZ_URL", "").strip()
    direct_host = os.environ.get("VPS_DIRECT_HOST_HEADER", "").strip()
    proxied_url = os.environ.get("VPS_PROXIED_READYZ_URL", "").strip()

    direct_ok = _http_ready(direct_url, host_header=direct_host, insecure_tls=True) if direct_url else False
    proxied_ok = _http_ready(proxied_url) if proxied_url else direct_ok

    # Healthy if either path succeeds (avoids false failover on single-path ISP routing blip)
    healthy = direct_ok or proxied_ok
    return healthy, {"direct_ok": direct_ok, "proxied_ok": proxied_ok}


def _check_nas_local() -> bool:
    hs_url = os.environ.get("NAS_HOMESTEAD_HEALTHZ_URL", "http://farm-app:8501/healthz").strip()
    inv_url = os.environ.get("NAS_INVENTORY_HEALTHZ_URL", "http://inventory:8600/healthz").strip()
    return _http_ready(hs_url) and _http_ready(inv_url)


def run_once(state: dict) -> dict:
    state["last_check_utc"] = _utc_now()
    nas_mode = _read_nas_mode()

    if not _nas_internet_healthy():
        print("[watchdog] NAS internet unreachable; skipping failover evaluation.", flush=True)
        _save_state(state)
        return state

    _ping_deadmans_switch()
    vps_ok, detail = _check_vps_two_path()
    state["last_probe"] = detail

    if vps_ok:
        state["consecutive_failures"] = 0
        state["consecutive_recoveries"] = int(state.get("consecutive_recoveries", 0)) + 1

        # Only auto-failback if enabled, currently on NAS, and NAS remained strictly readonly.
        if (
            AUTO_FAILBACK_READONLY
            and state.get("active_target") == "nas"
            and nas_mode == "readonly"
            and state["consecutive_recoveries"] >= RECOVER_THRESHOLD
        ):
            vps_ip = os.environ.get("VPS_PUBLIC_IP", "").strip()
            if vps_ip:
                res = switch_dns_target(vps_ip, proxied=True)
                state["active_target"] = "vps"
                state["last_switch_utc"] = _utc_now()
                msg = f"VPS recovered ({RECOVER_THRESHOLD} checks). Switched Cloudflare DNS back to VPS ({vps_ip})."
                _record_event(state, "auto_failback", msg)
                _notify_ntfy("Farm Failback to VPS", msg, priority="default")
                print(f"[watchdog] {msg} {res}", flush=True)
        _save_state(state)
        return state

    # VPS failed both paths
    state["consecutive_recoveries"] = 0
    state["consecutive_failures"] = int(state.get("consecutive_failures", 0)) + 1
    print(
        f"[watchdog] VPS probe failed ({state['consecutive_failures']}/{FAIL_THRESHOLD}): {detail}",
        flush=True,
    )

    if state.get("active_target") != "nas" and state["consecutive_failures"] >= FAIL_THRESHOLD:
        if not _check_nas_local():
            msg = "VPS unreachable, but local NAS apps failed /healthz. Holding DNS switch."
            _record_event(state, "failover_blocked", msg)
            _notify_ntfy("CRITICAL: VPS & NAS Unhealthy", msg, priority="urgent")
            _save_state(state)
            return state

        # Ensure NAS is readonly before automatic failover (never auto-promote to RW)
        if nas_mode != "primary":
            MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
            MODE_FILE.write_text("readonly\n", encoding="utf-8")

        nas_ip = os.environ.get("NAS_PUBLIC_IP", "").strip() or detect_public_ip()
        res = switch_dns_target(nas_ip, proxied=True)
        state["active_target"] = "nas"
        state["last_switch_utc"] = _utc_now()
        msg = (
            f"VPS unreachable ({FAIL_THRESHOLD} consecutive checks). "
            f"Cloudflare DNS switched to NAS ({nas_ip}) in READ-ONLY mode. "
            f"Use Ops Dashboard to promote NAS to Read-Write if outage is prolonged."
        )
        _record_event(state, "auto_failover", msg)
        _notify_ntfy("FAILOVER ACTIVE: NAS Read-Only", msg, priority="urgent")
        print(f"[watchdog] {msg} {res}", flush=True)

    _save_state(state)
    return state


def main() -> None:
    print(f"[watchdog] Starting failover watchdog (poll={POLL_SECONDS}s, threshold={FAIL_THRESHOLD})", flush=True)
    state = _load_state()
    while True:
        try:
            state = run_once(state)
        except Exception as exc:
            print(f"[watchdog] Error in loop: {exc}", flush=True)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
