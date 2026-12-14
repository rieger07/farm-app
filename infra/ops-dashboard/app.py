"""NAS Ops & Failover Console (Primary/Standby dashboard + guarded failover/failback controls)."""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import hmac
import html
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
from urllib.parse import urlsplit
import urllib.error
import urllib.request

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

# Allow importing cf_dns from sibling infra/failover directory
_FAILOVER_DIR = Path(os.environ.get("FAILOVER_DIR", "/app/failover"))
if str(_FAILOVER_DIR) not in sys.path:
    sys.path.insert(0, str(_FAILOVER_DIR))

from cf_dns import configured_records, detect_public_ip, get_dns_records, switch_dns_target  # noqa: E402

app = FastAPI(title="Farm Ops Console")

STATE_FILE = Path(os.environ.get("FAILOVER_STATE_FILE", "/state/failover_state.json"))
SNAPSHOT_FILE = Path(os.environ.get("SNAPSHOT_STATUS_JSON", "/state/snapshot_status.json"))
ACTION_LOG_FILE = Path(os.environ.get("ACTION_LOG_FILE", "/state/last_action.json"))
ACTION_LOCK_FILE = Path(os.environ.get("ACTION_LOCK_FILE", "/state/action.lock"))
MODE_FILE = Path(os.environ.get("APP_MODE_FILE", "/app/data/.runtime_mode"))
SCRIPTS_DIR = Path(os.environ.get("FAILOVER_SCRIPTS_DIR", "/app/failover/scripts"))

SESSION_COOKIE = "farm_ops_session"
_CSRF_SECRET = os.environ.get("OPS_ADMIN_TOKEN", "") or secrets.token_hex(24)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _admin_token() -> str:
    return os.environ.get("OPS_ADMIN_TOKEN", "").strip()


def _sign_session(token: str) -> str:
    return hmac.new(token.encode("utf-8"), b"farm-ops-session-v1", hashlib.sha256).hexdigest()


def _csrf_token() -> str:
    return hmac.new(_CSRF_SECRET.encode("utf-8"), b"farm-ops-csrf-v1", hashlib.sha256).hexdigest()[:32]


def _is_authenticated(request: Request) -> bool:
    token = _admin_token()
    if not token:
        # When OPS_ADMIN_TOKEN is unset, rely on Cloudflare Access / LAN firewall.
        return True
    cookie = request.cookies.get(SESSION_COOKIE, "")
    return bool(cookie) and hmac.compare_digest(cookie, _sign_session(token))


def _read_nas_mode() -> str:
    try:
        if MODE_FILE.is_file():
            val = MODE_FILE.read_text(encoding="utf-8").strip().lower()
            if val in ("primary", "readonly", "drain"):
                return val
    except OSError:
        pass
    return os.environ.get("APP_MODE", "readonly").strip().lower() or "readonly"


def _read_json(path: Path, default: dict) -> dict:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        pass
    return dict(default)


def _append_event(kind: str, detail: str) -> None:
    state = _read_json(STATE_FILE, {"active_target": "unknown", "events": []})
    state.setdefault("events", []).append({"timestamp_utc": _utc_now(), "kind": kind, "detail": detail})
    state["events"] = state["events"][-50:]
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _probe_json(url: str, *, host_header: str = "", insecure_tls: bool = False) -> dict:
    if not url:
        return {"reachable": False, "error": "not configured"}
    headers = {"Accept": "application/json", "User-Agent": "farm-ops/1.0"}
    if host_header:
        headers["Host"] = host_header
    parts = urlsplit(url)
    if parts.scheme == "https" and host_header:
        ctx = ssl._create_unverified_context() if insecure_tls else ssl.create_default_context()
        port = parts.port or 443
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        conn = http.client.HTTPSConnection(parts.hostname or "", port, timeout=4, context=ctx)
        try:
            sock = socket.create_connection((parts.hostname or "", port), timeout=4)
            conn.sock = ctx.wrap_socket(sock, server_hostname=host_header)
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            data = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw[:200]}
            data["reachable"] = True
            data["http_status"] = resp.status
            return data
        except Exception as exc:
            return {"reachable": False, "error": str(exc)}
        finally:
            conn.close()
    ctx = ssl._create_unverified_context() if insecure_tls else None
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=4, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            data["reachable"] = True
            data["http_status"] = resp.status
            return data
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read().decode("utf-8")
            data = json.loads(raw) if raw.strip().startswith("{") else {"error": str(exc)}
            data["reachable"] = True
            data["http_status"] = exc.code
            return data
        except Exception:
            return {"reachable": False, "error": str(exc)}
    except Exception as exc:
        return {"reachable": False, "error": str(exc)}


def _quick_links() -> list[tuple[str, str, str]]:
    """Return (group, label, url) links for the Admin Services command center."""
    nas_lan = os.environ.get("NAS_LAN_HOST", "").strip() or "192.168.50.216"
    candidates = [
        ("Apps", "Homestead Planner", os.environ.get("OPS_URL_FARM", "").strip() or "https://farm.ironcladsystems.dev"),
        ("Apps", "Iron Ledger", os.environ.get("OPS_URL_LEDGER", "").strip() or "https://ledger.ironcladsystems.dev"),
        ("Apps", "Marketing Site", os.environ.get("OPS_URL_SITE", "").strip() or "https://ironcladsystems.dev"),
        ("Observability", "Uptime Kuma", os.environ.get("OPS_URL_KUMA", "").strip() or f"http://{nas_lan}:12005"),
        ("Observability", "Beszel Metrics", os.environ.get("OPS_URL_BESZEL", "").strip() or f"http://{nas_lan}:12006"),
        ("Observability", "Dozzle Logs", os.environ.get("OPS_URL_DOZZLE", "").strip() or f"http://{nas_lan}:12007"),
        ("Infra", "Nginx Proxy Manager", os.environ.get("OPS_URL_NPM", "").strip()),
        ("Infra", "Cloudflare DNS", os.environ.get("OPS_URL_CLOUDFLARE", "").strip() or "https://dash.cloudflare.com"),
        ("Infra", "Healthchecks.io", os.environ.get("OPS_URL_HEALTHCHECKS", "").strip() or "https://healthchecks.io"),
        ("Infra", "GitHub Releases", os.environ.get("OPS_URL_GITHUB", "").strip() or "https://github.com/rieger07/farm-app/releases"),
    ]
    extra = os.environ.get("OPS_EXTRA_LINKS", "").strip()
    for item in extra.split(","):
        if "|" in item:
            lbl, url = item.split("|", 1)
            if lbl.strip() and url.strip():
                candidates.append(("Custom", lbl.strip(), url.strip()))
    return [(g, lbl, url) for g, lbl, url in candidates if url]


def _dns_summary() -> dict:
    zone_id = os.environ.get("CF_ZONE_ID", "").strip()
    token = os.environ.get("CF_API_TOKEN", "").strip()
    names = configured_records()
    vps_ip = os.environ.get("VPS_PUBLIC_IP", "").strip()
    nas_ip = os.environ.get("NAS_PUBLIC_IP", "").strip()
    if not nas_ip:
        try:
            nas_ip = detect_public_ip()
        except Exception:
            nas_ip = ""

    if not zone_id or not token or not names:
        return {"configured": False, "active_primary": "UNKNOWN", "records": []}

    try:
        recs = get_dns_records(zone_id, token, names)
        ips = {r.get("content") for r in recs}
        if ips == {vps_ip} and vps_ip:
            active = "VPS"
        elif ips == {nas_ip} and nas_ip:
            active = "NAS"
        elif not ips:
            active = "MISSING"
        else:
            active = "SPLIT / OTHER"
        return {
            "configured": True,
            "active_primary": active,
            "vps_ip": vps_ip,
            "nas_ip": nas_ip,
            "records": [{"name": r["name"], "ip": r["content"], "proxied": r["proxied"]} for r in recs],
        }
    except Exception as exc:
        return {"configured": True, "active_primary": "ERROR", "error": str(exc), "records": []}


def _run_guarded_command(action_name: str, cmd: list[str]) -> dict:
    ACTION_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(ACTION_LOCK_FILE, "w", encoding="utf-8") as lock_fp:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "action": action_name, "output": "Another failover action is already running."}
        started = _utc_now()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
            result = {
                "ok": proc.returncode == 0,
                "action": action_name,
                "returncode": proc.returncode,
                "started_utc": started,
                "finished_utc": _utc_now(),
                "output": (proc.stdout + "\n" + proc.stderr).strip(),
            }
        except Exception as exc:
            result = {
                "ok": False,
                "action": action_name,
                "returncode": -1,
                "started_utc": started,
                "finished_utc": _utc_now(),
                "output": str(exc),
            }
        ACTION_LOG_FILE.write_text(json.dumps(result, indent=2), encoding="utf-8")
        _append_event(action_name, f"rc={result['returncode']} ok={result['ok']}")
        return result


@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "ops-dashboard", "nas_mode": _read_nas_mode()}


@app.get("/api/fence")
def api_fence():
    """Lightweight fence endpoint polled by VPS Zettle sync to prevent dual-primary polling."""
    nas_mode = _read_nas_mode()
    return {"fenced": nas_mode == "primary", "nas_mode": nas_mode, "timestamp_utc": _utc_now()}


@app.get("/login", response_class=HTMLResponse)
def login_page(err: str = ""):
    err_html = f'<p class="err">{html.escape(err)}</p>' if err else ""
    return f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Farm Ops Login</title>
<style>body{{font-family:system-ui,sans-serif;background:#f4f2eb;color:#1d241f;display:grid;place-items:center;min-height:100vh;margin:0}}
.card{{background:#fff;border:1px solid #d9d5c8;border-radius:12px;padding:24px;width:min(360px,92vw)}}
input,button{{width:100%;padding:10px;border-radius:8px;font-size:15px;box-sizing:border-box;margin-top:10px}}
input{{border:1px solid #c5c0b2}}button{{background:#2d5a43;color:#fff;border:0;font-weight:600;cursor:pointer}}
.err{{color:#8b261d;font-size:13px}}</style></head>
<body><form class="card" method="post" action="/login"><h2>Farm Ops Console</h2>{err_html}
<input type="password" name="token" placeholder="OPS_ADMIN_TOKEN" required autofocus>
<button type="submit">Sign in</button></form></body></html>"""


@app.post("/login")
def login_submit(request: Request, token: str = Form(...)):
    expected = _admin_token()
    if not expected or hmac.compare_digest(token.strip(), expected):
        resp = RedirectResponse("/", status_code=303)
        if expected:
            is_https = (
                request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
                or request.url.scheme == "https"
            )
            resp.set_cookie(
                SESSION_COOKIE,
                _sign_session(expected),
                httponly=True,
                secure=is_https,
                samesite="lax",
                max_age=7 * 86400,
            )
        return resp
    return RedirectResponse("/login?err=Invalid+token", status_code=303)


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, msg: str = ""):
    if not _is_authenticated(request):
        return RedirectResponse("/login", status_code=303)

    dns = _dns_summary()
    nas_mode = _read_nas_mode()
    vps_hs = _probe_json(
        os.environ.get("VPS_DIRECT_READYZ_URL", "").strip(),
        host_header=os.environ.get("VPS_DIRECT_HOST_HEADER", "").strip(),
        insecure_tls=True,
    )
    nas_hs = _probe_json(os.environ.get("NAS_HOMESTEAD_HEALTHZ_URL", "http://farm-app:8501/healthz"))
    nas_inv = _probe_json(os.environ.get("NAS_INVENTORY_HEALTHZ_URL", "http://inventory:8600/healthz"))
    snap = _read_json(SNAPSHOT_FILE, {})
    state = _read_json(STATE_FILE, {"events": []})
    last_action = _read_json(ACTION_LOG_FILE, {})

    active = dns.get("active_primary", "UNKNOWN")
    banner_cls = "ok" if active == "VPS" else ("warn" if active == "NAS" else "err")
    csrf = _csrf_token()

    dns_rows = "".join(
        f"<tr><td>{html.escape(r['name'])}</td><td><code>{html.escape(r['ip'])}</code></td><td>{'Proxied' if r['proxied'] else 'DNS only'}</td></tr>"
        for r in dns.get("records", [])
    ) or "<tr><td colspan='3'>Cloudflare DNS not configured.</td></tr>"

    events_html = "".join(
        f"<li><time class=\"local-ts\" datetime=\"{html.escape(str(ev.get('timestamp_utc','')))}\" title=\"{html.escape(str(ev.get('timestamp_utc','')))}\"><code>{html.escape(str(ev.get('timestamp_utc','')))}</code></time> <b>{html.escape(str(ev.get('kind','')))}</b> — {html.escape(str(ev.get('detail','')))}</li>"
        for ev in reversed(state.get("events", [])[-15:])
    ) or "<li>No failover events recorded yet.</li>"

    vps_healthy_primary = bool(vps_hs.get("ready")) and vps_hs.get("mode") == "primary"
    can_ro_failback = (
        nas_mode == "readonly"
        and (active != "VPS" or vps_hs.get("mode") == "drain")
        and (bool(vps_hs.get("ready")) or (bool(vps_hs.get("reachable")) and vps_hs.get("mode") == "drain"))
    )
    can_promote_nas = nas_mode != "primary" and not (active == "VPS" and vps_healthy_primary)
    vps_fp = vps_hs.get("db_fingerprint")
    nas_fp = nas_hs.get("db_fingerprint")
    if vps_fp and nas_fp:
        sync_badge = (
            f'<span class="pill green">Data In Sync ({html.escape(str(nas_fp))})</span>'
            if vps_fp == nas_fp
            else f'<span class="pill amber">Syncing ({html.escape(str(nas_fp))} != {html.escape(str(vps_fp))})</span>'
        )
    else:
        sync_badge = ""
    last_out = html.escape(last_action.get("output", "")) if last_action else ""
    msg_html = f'<div class="notice">{html.escape(msg)}</div>' if msg else ""

    now_utc = _utc_now()
    snap_ts = str(snap.get("timestamp_utc") or "")
    snap_ts_html = (
        f'<time class="local-ts" datetime="{html.escape(snap_ts)}" title="{html.escape(snap_ts)}">{html.escape(snap_ts)}</time>'
        if snap_ts
        else "none"
    )
    links_html = "".join(
        f'<a class="qlink" href="{html.escape(url)}" target="_blank" rel="noopener"><small>{html.escape(grp)}</small><b>{html.escape(lbl)} ↗</b></a>'
        for grp, lbl, url in _quick_links()
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Farm Ops · Primary / Standby Console</title>
<style>
body{{font-family:system-ui,-apple-system,sans-serif;background:#f4f2eb;color:#1d241f;margin:0;padding:18px}}
.wrap{{max-width:980px;margin:0 auto}}
.banner{{padding:16px 20px;border-radius:12px;margin-bottom:16px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}}
.banner.ok{{background:#e4efe7;border:1px solid #a9c7b2}}.banner.warn{{background:#fbf0d9;border:1px solid #e2c68f}}.banner.err{{background:#f8e2df;border:1px solid #e4b4ad}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(290px,1fr));gap:14px;margin-bottom:16px}}
.card{{background:#fff;border:1px solid #dfd9cb;border-radius:12px;padding:16px}}
h1,h2,h3{{margin:0 0 10px}}h1{{font-size:20px}}h2{{font-size:16px}}
.pill{{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700;text-transform:uppercase}}
.pill.green{{background:#d7eadc;color:#1c4730}}.pill.amber{{background:#f7e5be;color:#6e4b08}}.pill.red{{background:#f5d5d0;color:#7a1c14}}
table{{width:100%;border-collapse:collapse;font-size:13px}}td,th{{text-align:left;padding:6px;border-bottom:1px solid #eee}}
.actions{{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px}}
.btn{{padding:10px 12px;border-radius:8px;border:1px solid #c6c0b2;background:#fff;font-weight:600;cursor:pointer;width:100%;font-size:13px}}
.btn.primary{{background:#2d5a43;color:#fff;border-color:#2d5a43}}.btn.warn{{background:#9a6700;color:#fff;border-color:#9a6700}}.btn.danger{{background:#9e2a22;color:#fff;border-color:#9e2a22}}
.btn:disabled{{opacity:.45;cursor:not-allowed}}
input.confirm{{width:100%;padding:7px;margin-bottom:6px;border:1px solid #ccc;border-radius:6px;box-sizing:border-box;font-size:13px}}
pre{{background:#181c1a;color:#e7efe9;padding:12px;border-radius:8px;overflow:auto;font-size:12px;max-height:240px}}
.notice{{background:#e8f0fe;border:1px solid #b6cef8;padding:10px 14px;border-radius:8px;margin-bottom:14px;font-size:13px}}
.qlinks{{display:grid;grid-template-columns:repeat(auto-fill,minmax(165px,1fr));gap:8px}}
.qlink{{display:flex;flex-direction:column;gap:2px;padding:10px 12px;border:1px solid #dfd9cb;border-radius:8px;background:#faf8f3;color:#1d241f;text-decoration:none;font-size:13px}}
.qlink:hover{{border-color:#2d5a43;background:#eef5f0}}
.qlink small{{font-size:10px;text-transform:uppercase;letter-spacing:.05em;color:#667067}}
ul{{padding-left:18px;font-size:13px;line-height:1.5}}
</style></head><body><div class="wrap">
{msg_html}
<div class="banner {banner_cls}">
  <div><h1>Active Primary: {html.escape(active)}</h1>
  <small>NAS Mode: <b>{html.escape(nas_mode.upper())}</b> · Updated <time class="local-ts" datetime="{now_utc}" title="{now_utc}">{now_utc}</time> <span style="opacity:.75">(UTC: <code>{now_utc}</code>)</span></small></div>
  <a href="/" class="btn" style="width:auto;text-decoration:none;color:inherit">Refresh</a>
</div>

<div class="grid">
  <div class="card">
    <h2>VPS (Primary Host)</h2>
    <p><span class="pill {'green' if vps_hs.get('reachable') else 'red'}">{'Reachable' if vps_hs.get('reachable') else 'Unreachable'}</span>
       <span class="pill {'green' if vps_hs.get('ready') else 'amber'}">{html.escape(str(vps_hs.get('mode', 'unknown')))}</span></p>
    <p style="font-size:13px">Schema: <b>v{html.escape(str(vps_hs.get('db_schema_version','-')))}</b> · Data hash: <code>{html.escape(str(vps_fp or '-'))}</code> · In-flight: <b>{html.escape(str(vps_hs.get('in_flight','-')))}</b> · Uptime: <b>{html.escape(str(vps_hs.get('uptime_seconds','-')))}s</b></p>
    {'<small style="color:#8b261d">' + html.escape(str(vps_hs.get('error',''))) + '</small>' if not vps_hs.get('reachable') else ''}
  </div>
  <div class="card">
    <h2>NAS (Standby Host)</h2>
    <p><span class="pill {'green' if nas_hs.get('reachable') and nas_inv.get('reachable') else 'red'}">{'Apps Healthy' if nas_hs.get('reachable') and nas_inv.get('reachable') else 'Degraded'}</span>
       <span class="pill {'amber' if nas_mode == 'readonly' else ('green' if nas_mode == 'primary' else 'red')}">{html.escape(nas_mode)}</span>
       {sync_badge}</p>
    <p style="font-size:13px">Schema: <b>v{html.escape(str(nas_hs.get('db_schema_version','-')))}</b> · Data hash: <code>{html.escape(str(nas_fp or '-'))}</code> · Replica lag: <b>{html.escape(str(nas_hs.get('replica_lag_seconds','-')))}s</b></p>
    <p style="font-size:13px">Last snapshot: <b>{snap_ts_html}</b> ({html.escape(str(snap.get('integrity','-')))} · users={html.escape(str(snap.get('counts',{}).get('users','-')))} batches={html.escape(str(snap.get('counts',{}).get('batches','-')))} sales={html.escape(str(snap.get('counts',{}).get('sales','-')))})</p>
  </div>
</div>

<div class="card" style="margin-bottom:16px">
  <h2>Failover &amp; Failback Controls</h2>
  <div class="actions">
    <form method="post" action="/actions/drain-to-nas" onsubmit="return confirm('Drain VPS and route traffic to NAS in Read-Only mode?')">
      <input type="hidden" name="csrf" value="{csrf}">
      <button class="btn warn" type="submit">Drain VPS → NAS (Read-Only)</button>
    </form>
    <form method="post" action="/actions/force-nas-ro" onsubmit="return confirm('Switch Cloudflare DNS immediately to NAS in Read-Only mode?')">
      <input type="hidden" name="csrf" value="{csrf}">
      <button class="btn warn" type="submit">Force Failover → NAS (Read-Only)</button>
    </form>
    <form method="post" action="/actions/failback-ro" onsubmit="return confirm('Switch Cloudflare DNS back to VPS?')">
      <input type="hidden" name="csrf" value="{csrf}">
      <button class="btn primary" type="submit" {'disabled' if not can_ro_failback else ''}>Failback → VPS (from Read-Only)</button>
    </form>
    <form method="post" action="/actions/promote-nas">
      <input type="hidden" name="csrf" value="{csrf}">
      <input class="confirm" name="confirm_text" placeholder="Type PROMOTE to unlock RW" required {'disabled' if not can_promote_nas else ''}>
      <button class="btn danger" type="submit" {'disabled' if not can_promote_nas else ''}>Promote NAS → Read-Write</button>
    </form>
    <form method="post" action="/actions/failback-rw">
      <input type="hidden" name="csrf" value="{csrf}">
      <input class="confirm" name="confirm_text" placeholder="Type FAILBACK to push DB → VPS" required>
      <button class="btn primary" type="submit" {'disabled' if nas_mode != 'primary' else ''}>Sync &amp; Failback → VPS (from RW)</button>
    </form>
  </div>
</div>

<div class="card" style="margin-bottom:16px">
  <h2>Admin Services &amp; Quick Links</h2>
  <div class="qlinks">{links_html}</div>
</div>

<div class="grid">
  <div class="card">
    <h2>Cloudflare DNS A Records</h2>
    <table><thead><tr><th>Host</th><th>Target IP</th><th>Mode</th></tr></thead><tbody>{dns_rows}</tbody></table>
  </div>
  <div class="card">
    <h2>Recent Failover Events</h2>
    <ul>{events_html}</ul>
  </div>
</div>

{f'<div class="card"><h2>Last Action Output ({html.escape(str(last_action.get("action","")))} · rc={html.escape(str(last_action.get("returncode","")))})</h2><pre>{last_out}</pre></div>' if last_action else ''}
</div>
<script>
document.querySelectorAll('time.local-ts[datetime]').forEach(function(el) {{
  var d = new Date(el.getAttribute('datetime'));
  if (!isNaN(d.getTime())) {{
    el.textContent = d.toLocaleString(undefined, {{
      year: 'numeric', month: 'short', day: 'numeric',
      hour: 'numeric', minute: '2-digit', second: '2-digit',
      timeZoneName: 'short'
    }});
  }}
}});
</script>
</body></html>"""


def _check_post_auth(request: Request, csrf: str) -> bool:
    return _is_authenticated(request) and hmac.compare_digest(csrf, _csrf_token())


@app.post("/actions/drain-to-nas")
def action_drain_to_nas(request: Request, csrf: str = Form(...)):
    if not _check_post_auth(request, csrf):
        return RedirectResponse("/login", status_code=303)
    res = _run_guarded_command("drain_to_nas", ["sh", str(SCRIPTS_DIR / "drain.sh")])
    return RedirectResponse(f"/?msg=Drain+finished+(ok={res['ok']})", status_code=303)


@app.post("/actions/force-nas-ro")
def action_force_nas_ro(request: Request, csrf: str = Form(...)):
    if not _check_post_auth(request, csrf):
        return RedirectResponse("/login", status_code=303)
    if _read_nas_mode() != "primary":
        MODE_FILE.parent.mkdir(parents=True, exist_ok=True)
        MODE_FILE.write_text("readonly\n", encoding="utf-8")
    nas_ip = os.environ.get("NAS_PUBLIC_IP", "").strip() or detect_public_ip()
    switch_dns_target(nas_ip, proxied=True)
    _append_event("manual_failover_ro", f"Switched Cloudflare DNS to NAS ({nas_ip}) in readonly mode.")
    return RedirectResponse("/?msg=Switched+DNS+to+NAS+(Read-Only)", status_code=303)


@app.post("/actions/failback-ro")
def action_failback_ro(request: Request, csrf: str = Form(...)):
    if not _check_post_auth(request, csrf):
        return RedirectResponse("/login", status_code=303)
    if _read_nas_mode() != "readonly":
        return RedirectResponse("/?msg=Blocked:+NAS+is+not+in+readonly+mode.+Use+RW+failback.", status_code=303)
    vps_ip = os.environ.get("VPS_PUBLIC_IP", "").strip()
    if not vps_ip:
        return RedirectResponse("/?msg=VPS_PUBLIC_IP+is+not+configured.", status_code=303)
    vps_ssh = os.environ.get("VPS_SSH_TARGET", "").strip()
    if vps_ssh:
        vps_port = os.environ.get("VPS_SSH_PORT", "22").strip() or "22"
        vps_key = os.environ.get("VPS_SSH_KEY", "/etc/failover/vps_id_ed25519").strip()
        res = _run_guarded_command(
            "vps_promote_before_ro_failback",
            [
                "ssh",
                "-p",
                vps_port,
                "-i",
                vps_key,
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                "ConnectTimeout=10",
                vps_ssh,
                "promote",
            ],
        )
        if not res["ok"]:
            return RedirectResponse("/?msg=Failed+to+promote+VPS+from+drain+mode.+Check+Last+Action+Output.", status_code=303)
    switch_dns_target(vps_ip, proxied=True)
    _append_event("manual_failback_ro", f"Promoted VPS (if drained) and switched Cloudflare DNS back to VPS ({vps_ip}).")
    return RedirectResponse("/?msg=Switched+DNS+back+to+VPS", status_code=303)


@app.post("/actions/promote-nas")
def action_promote_nas(request: Request, csrf: str = Form(...), confirm_text: str = Form("")):
    if not _check_post_auth(request, csrf):
        return RedirectResponse("/login", status_code=303)
    if confirm_text.strip() != "PROMOTE":
        return RedirectResponse("/?msg=Type+PROMOTE+exactly+to+confirm+read-write+promotion.", status_code=303)
    dns = _dns_summary()
    vps_hs = _probe_json(
        os.environ.get("VPS_DIRECT_READYZ_URL", "").strip(),
        host_header=os.environ.get("VPS_DIRECT_HOST_HEADER", "").strip(),
        insecure_tls=True,
    )
    if dns.get("active_primary") == "VPS" and vps_hs.get("ready") and vps_hs.get("mode") == "primary":
        return RedirectResponse("/?msg=Blocked:+VPS+is+healthy+primary.+Drain+VPS+first+before+promoting+NAS.", status_code=303)
    res = _run_guarded_command("promote_nas_rw", ["sh", str(SCRIPTS_DIR / "promote-nas.sh")])
    return RedirectResponse(f"/?msg=Promote+finished+(ok={res['ok']})", status_code=303)


@app.post("/actions/failback-rw")
def action_failback_rw(request: Request, csrf: str = Form(...), confirm_text: str = Form("")):
    if not _check_post_auth(request, csrf):
        return RedirectResponse("/login", status_code=303)
    if confirm_text.strip() != "FAILBACK":
        return RedirectResponse("/?msg=Type+FAILBACK+exactly+to+confirm+DB+push+to+VPS.", status_code=303)
    res = _run_guarded_command("failback_vps_rw", ["sh", str(SCRIPTS_DIR / "failback-vps.sh")])
    return RedirectResponse(f"/?msg=Failback+finished+(ok={res['ok']})", status_code=303)
