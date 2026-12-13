#!/usr/bin/env sh
# Planned maintenance drain: puts VPS into drain mode, waits for in-flight requests,
# checkpoints SQLite WAL, waits for Litestream flush, and switches Cloudflare DNS to NAS (readonly).
# Can run locally on VPS or remotely from NAS via SSH (set VPS_SSH_TARGET=user@vps-host).
set -eu

VPS_SSH_TARGET="${VPS_SSH_TARGET:-}"
VPS_SSH_PORT="${VPS_SSH_PORT:-22}"
VPS_SSH_KEY="${VPS_SSH_KEY:-/etc/failover/vps_id_ed25519}"
VPS_DATA_DIR="${VPS_DATA_DIR:-/var/lib/docker/volumes/farm-app_farm-data/_data}"
VPS_HEALTH_URL="${VPS_HEALTH_URL:-http://127.0.0.1:8501/healthz}"
NAS_MODE_FILE="${APP_MODE_FILE:-/app/data/.runtime_mode}"
CF_DNS_SCRIPT="${CF_DNS_SCRIPT:-/app/failover/cf_dns.py}"

run_vps() {
  if [ -n "$VPS_SSH_TARGET" ]; then
    ssh -p "$VPS_SSH_PORT" -i "$VPS_SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$VPS_SSH_TARGET" "$1"
  else
    sh -c "$1"
  fi
}

echo "[drain] 1. Putting VPS into drain mode..."
run_vps "printf 'drain\n' > '${VPS_DATA_DIR}/.runtime_mode'"

echo "[drain] 2. Waiting for VPS in-flight requests to reach 0 (max 30s)..."
i=0
while [ "$i" -lt 15 ]; do
  inflight="$(run_vps "python3 -c \"import json,urllib.request; d=json.loads(urllib.request.urlopen('${VPS_HEALTH_URL}',timeout=3).read()); print(d.get('in_flight',0))\"" 2>/dev/null || echo "0")"
  if [ "$inflight" = "0" ]; then
    echo "[drain] In-flight requests: 0"
    break
  fi
  echo "[drain] Waiting... in_flight=$inflight"
  sleep 2
  i=$((i + 1))
done

echo "[drain] 3. Checkpointing VPS SQLite WAL..."
run_vps "sqlite3 '${VPS_DATA_DIR}/homestead.db' 'PRAGMA wal_checkpoint(TRUNCATE);'" || true

echo "[drain] 4. Waiting 5s for Litestream to flush final WAL frames to NAS..."
sleep 5

if [ -f "$NAS_MODE_FILE" ] || [ -d "$(dirname "$NAS_MODE_FILE")" ]; then
  printf 'readonly\n' > "$NAS_MODE_FILE"
fi

if [ -x /app/litestream/standby-sync.sh ]; then
  echo "[drain] 5. Triggering immediate NAS standby DB restore..."
  /app/litestream/standby-sync.sh --once || true
fi

echo "[drain] 6. Switching Cloudflare DNS A records to NAS (Read-Only)..."
python3 "$CF_DNS_SCRIPT" switch nas

echo "[drain] Done. VPS is drained and traffic is routed to NAS in READ-ONLY mode."
