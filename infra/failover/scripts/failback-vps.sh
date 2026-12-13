#!/usr/bin/env sh
# Guided failback from promoted NAS (Read-Write) back to VPS (Primary).
# Drains NAS, verifies snapshot integrity, pushes DB over SSH to VPS, rotates old Litestream
# generation to prevent WAL conflicts, promotes VPS, switches Cloudflare DNS, and demotes NAS to readonly.
set -eu

DB_PATH="${FARM_DB_PATH:-/app/data/homestead.db}"
DB_DIR="$(dirname "$DB_PATH")"
MODE_FILE="${APP_MODE_FILE:-$DB_DIR/.runtime_mode}"
REPLICA_DIR="${REPLICA_DIR:-/backups/litestream/homestead}"
VPS_SSH_TARGET="${VPS_SSH_TARGET:?VPS_SSH_TARGET (e.g. deploy@vps-ip) must be set}"
VPS_SSH_PORT="${VPS_SSH_PORT:-22}"
VPS_SSH_KEY="${VPS_SSH_KEY:-/etc/failover/vps_id_ed25519}"
VPS_DATA_DIR="${VPS_DATA_DIR:-/var/lib/docker/volumes/farm-app_farm-data/_data}"
VPS_COMPOSE_DIR="${VPS_COMPOSE_DIR:-/opt/farm-app}"
CF_DNS_SCRIPT="${CF_DNS_SCRIPT:-/app/failover/cf_dns.py}"

ssh_vps() {
  ssh -p "$VPS_SSH_PORT" -i "$VPS_SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "$VPS_SSH_TARGET" "$1"
}

echo "[failback] 1. Putting VPS into drain mode and stopping VPS Litestream..."
ssh_vps "printf 'drain\n' > '${VPS_DATA_DIR}/.runtime_mode' && (cd '${VPS_COMPOSE_DIR}' && docker compose stop litestream || true)"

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

echo "[failback] 4. Copying snapshot to VPS over SSH..."
scp -P "$VPS_SSH_PORT" -i "$VPS_SSH_KEY" -o StrictHostKeyChecking=accept-new "$snap" "${VPS_SSH_TARGET}:${VPS_DATA_DIR}/homestead.db.incoming"
rm -f "$snap"

echo "[failback] 5. Verifying SHA-256 and SQLite integrity on VPS..."
ssh_vps "set -e
  remote_sha=\$(sha256sum '${VPS_DATA_DIR}/homestead.db.incoming' | awk '{print \$1}')
  [ \"\$remote_sha\" = '${local_sha}' ]
  check=\$(sqlite3 '${VPS_DATA_DIR}/homestead.db.incoming' 'PRAGMA integrity_check;')
  [ \"\$check\" = 'ok' ]
  mv -f '${VPS_DATA_DIR}/homestead.db.incoming' '${VPS_DATA_DIR}/homestead.db'
  rm -f '${VPS_DATA_DIR}/homestead.db-wal' '${VPS_DATA_DIR}/homestead.db-shm'
  rm -rf '${VPS_DATA_DIR}/.homestead.db-litestream'
"

echo "[failback] 6. Rotating old NAS Litestream replica generation and unlocking SFTP directory..."
if [ -d "$REPLICA_DIR" ]; then
  chmod -R u+w "$REPLICA_DIR" || true
  mv "$REPLICA_DIR" "${REPLICA_DIR}.pre-failback-${ts}"
fi
mkdir -p "$REPLICA_DIR"
chmod 755 "$REPLICA_DIR"

echo "[failback] 7. Promoting VPS to primary and restarting VPS Litestream..."
ssh_vps "printf 'primary\n' > '${VPS_DATA_DIR}/.runtime_mode' && (cd '${VPS_COMPOSE_DIR}' && docker compose start litestream || true)"
sleep 5

echo "[failback] 8. Switching Cloudflare DNS A records back to VPS..."
python3 "$CF_DNS_SCRIPT" switch vps

echo "[failback] 9. Demoting NAS back to readonly standby..."
printf 'readonly\n' > "$MODE_FILE"

echo "[failback] Failback complete. VPS is PRIMARY and NAS is READ-ONLY standby."
