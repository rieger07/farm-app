"""Cloudflare DNS API helper for VPS/NAS failover and active-primary discovery.

Uses only Python's standard library so it runs inside minimal containers without extra deps.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

CF_API_BASE = "https://api.cloudflare.com/client/v4"


def _cf_request(method: str, path: str, token: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{CF_API_BASE}{path}",
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not body.get("success"):
        raise RuntimeError(f"Cloudflare API error: {body.get('errors')}")
    return body


def detect_public_ip() -> str:
    """Resolve current WAN IP via Cloudflare's trace endpoint."""
    req = urllib.request.Request("https://1.1.1.1/cdn-cgi/trace", headers={"User-Agent": "farm-failover/1.0"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        text = resp.read().decode("utf-8", errors="ignore")
    for line in text.splitlines():
        if line.startswith("ip="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("Could not parse WAN IP from 1.1.1.1/cdn-cgi/trace")


def configured_records() -> list[str]:
    """Return comma-separated FQDNs from CF_DNS_RECORDS."""
    raw = os.environ.get("CF_DNS_RECORDS", "").strip()
    return [r.strip().rstrip(".") for r in raw.split(",") if r.strip()]


def get_dns_records(zone_id: str, token: str, names: list[str] | None = None) -> list[dict]:
    """Fetch A records in the zone, optionally filtered to specific FQDNs."""
    body = _cf_request("GET", f"/zones/{zone_id}/dns_records?type=A&per_page=100", token)
    records = body.get("result", [])
    if names:
        wanted = {n.lower() for n in names}
        records = [r for r in records if str(r.get("name", "")).lower() in wanted]
    return records


def switch_dns_target(target_ip: str, *, proxied: bool = True) -> list[dict]:
    """Point all configured CF_DNS_RECORDS A records to target_ip."""
    zone_id = os.environ.get("CF_ZONE_ID", "").strip()
    token = os.environ.get("CF_API_TOKEN", "").strip()
    names = configured_records()
    if not zone_id or not token or not names:
        raise RuntimeError("CF_ZONE_ID, CF_API_TOKEN, and CF_DNS_RECORDS must be set.")

    existing = get_dns_records(zone_id, token, names)
    by_name = {str(r["name"]).lower(): r for r in existing}
    results: list[dict] = []
    for name in names:
        rec = by_name.get(name.lower())
        if not rec:
            results.append({"name": name, "ok": False, "error": "A record not found in Cloudflare zone"})
            continue
        if rec.get("content") == target_ip and bool(rec.get("proxied")) == proxied:
            results.append({"name": name, "ok": True, "changed": False, "ip": target_ip})
            continue
        _cf_request(
            "PATCH",
            f"/zones/{zone_id}/dns_records/{rec['id']}",
            token,
            {
                "type": "A",
                "name": rec["name"],
                "content": target_ip,
                "ttl": 1,
                "proxied": proxied,
            },
        )
        results.append({"name": name, "ok": True, "changed": True, "ip": target_ip})
    return results


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print("Usage: cf_dns.py status | switch <ip|nas|vps>", file=sys.stderr)
        return 2
    cmd = argv[1].lower()
    if cmd == "status":
        zone_id = os.environ.get("CF_ZONE_ID", "").strip()
        token = os.environ.get("CF_API_TOKEN", "").strip()
        recs = get_dns_records(zone_id, token, configured_records())
        print(json.dumps([{"name": r["name"], "ip": r["content"], "proxied": r["proxied"]} for r in recs], indent=2))
        return 0
    if cmd == "switch" and len(argv) >= 3:
        target = argv[2].strip()
        if target == "vps":
            ip = os.environ["VPS_PUBLIC_IP"].strip()
        elif target == "nas":
            ip = os.environ.get("NAS_PUBLIC_IP", "").strip() or detect_public_ip()
        else:
            ip = target
        res = switch_dns_target(ip, proxied=True)
        print(json.dumps({"target_ip": ip, "records": res}, indent=2))
        return 0 if all(r.get("ok") for r in res) else 1
    print("Unknown command.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
