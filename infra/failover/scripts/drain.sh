#!/usr/bin/env sh
# Planned maintenance drain: puts VPS into drain mode via restricted SSH helper,
# waits for in-flight requests, checkpoints SQLite WAL, waits for Litestream flush,
# and switches Cloudflare DNS to NAS (readonly).
set -eu

VPS_SSH_TARGET="${VPS_SSH_TARGET:?VPS_SSH_TARGET (e.g. deploy@vps-ip) must be set}"
VPS_SSH_PORT="${VPS_SSH_PORT:-22}"
VPS_SSH_KEY="${VPS_SSH_KEY:-/etc/failover/vps_id_ed25519}"
NAS_MODE_FILE="${APP_MODE_FILE:-/app/data/.runtime_mode}"
CF_DNS_SCRIPT="${CF_DNS_SCRIPT:-/app/failover/cf_dns.py}"

vps_cmd() {
  ssh -p "$VPS_SSH_PORT" -i "$VPS_SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$VPS_SSH_TARGET" "$1"
}

echo "[drain] 1. Putting VPS into drain mode..."
vps_cmd "drain"

echo "[drain] 2. Waiting for VPS in-flight requests to reach 0 (max 30s)..."
i=0
while [ "$i" -lt 15 ]; do
  inflight="$(vps_cmd "inflight" 2>/dev/null | tr -d '[:space:]' || echo "0")"
  if [ "$inflight" = "0" ] || [ -z "$inflight" ]; then
    echo "[drain] In-flight requests: 0"
    break
  fi
  echo "[drain] Waiting... in_flight=$inflight"
  sleep 2
  i=$((i + 1))
done

echo "[drain] 3. Checkpointing VPS SQLite WAL..."
vps_cmd "checkpoint" || true

echo "[drain] 4. Waiting 5s for Litestream to flush final WAL frames to NAS..."
sleep 5

if [ -d "$(dirname "$NAS_MODE_FILE")" ]; then
  printf 'readonly\n' > "$NAS_MODE_FILE"
fi

if [ -x /app/litestream/standby-sync.sh ]; then
  echo "[drain] 5. Triggering immediate NAS standby DB restore..."
  /app/litestream/standby-sync.sh --once || true
fi

echo "[drain] 6. Switching Cloudflare DNS A records to NAS (Read-Only)..."
python3 "$CF_DNS_SCRIPT" switch nas

echo "[drain] Done. VPS is drained and traffic is routed to NAS in READ-ONLY mode."
