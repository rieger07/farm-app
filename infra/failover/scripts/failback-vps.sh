#!/usr/bin/env sh
# Guided failback from promoted NAS (Read-Write) back to VPS (Primary).
# Uses the VPS restricted forced-command helper (/root/failover-helper.sh) over SSH —
# no interactive shell and no scp required.
set -eu

DB_PATH="${FARM_DB_PATH:-/app/data/homestead.db}"
DB_DIR="$(dirname "$DB_PATH")"
MODE_FILE="${APP_MODE_FILE:-$DB_DIR/.runtime_mode}"
REPLICA_DIR="${REPLICA_DIR:-/backups/litestream/homestead}"
VPS_SSH_TARGET="${VPS_SSH_TARGET:?VPS_SSH_TARGET (e.g. deploy@vps-ip) must be set}"
VPS_SSH_PORT="${VPS_SSH_PORT:-22}"
VPS_SSH_KEY="${VPS_SSH_KEY:-/etc/failover/vps_id_ed25519}"
CF_DNS_SCRIPT="${CF_DNS_SCRIPT:-/app/failover/cf_dns.py}"

vps_cmd() {
  ssh -p "$VPS_SSH_PORT" -i "$VPS_SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$VPS_SSH_TARGET" "$1"
}

echo "[failback] 1. Preparing VPS for failback (drain mode + stop VPS Litestream)..."
vps_cmd "prepare-failback"

echo "[failback] 2. Putting NAS into drain mode..."
printf 'drain\n' > "$MODE_FILE"
sleep 3

echo "[failback] 3. Creating verified SQLite backup snapshot on NAS..."
ts="$(date -u +%Y%m%d_%H%M%S)"
snap="/tmp/homestead_failback_${ts}.db"
rm -f "$snap"
sqlite3 "$DB_PATH" ".backup '${snap}'"
integrity="$(sqlite3 "$snap" "PRAGMA integrity_check;")"
if [ "$integrity" != "ok" ]; then
  echo "[failback] ERROR: NAS snapshot integrity_check failed: $integrity" >&2
  exit 1
fi
local_sha="$(sha256sum "$snap" | awk '{print $1}')"
echo "[failback] Snapshot verified (sha256=$local_sha)"

echo "[failback] 4. Streaming verified DB to VPS via restricted helper (receive-db)..."
ssh -p "$VPS_SSH_PORT" -i "$VPS_SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 "$VPS_SSH_TARGET" "receive-db ${local_sha}" < "$snap"
rm -f "$snap"

echo "[failback] 5. Rotating old NAS Litestream replica generation and unlocking SFTP directory..."
prev_replica="${REPLICA_DIR}.pre-failback-${ts}"
if [ -d "$REPLICA_DIR" ]; then
  chmod -R ug+w "$REPLICA_DIR" || true
  mkdir -p "$prev_replica"
  mv "$REPLICA_DIR"/* "$prev_replica"/ 2>/dev/null || true
else
  mkdir -p "$REPLICA_DIR"
  chmod 775 "$REPLICA_DIR"
fi

echo "[failback] 6. Promoting VPS to primary and restarting VPS Litestream..."
vps_cmd "promote"
sleep 5

echo "[failback] 7. Switching Cloudflare DNS A records back to VPS..."
python3 "$CF_DNS_SCRIPT" switch vps

echo "[failback] 8. Demoting NAS back to readonly standby..."
printf 'readonly\n' > "$MODE_FILE"

echo "[failback] Failback complete. VPS is PRIMARY and NAS is READ-ONLY standby."
