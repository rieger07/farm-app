#!/usr/bin/env sh
# Manually promote NAS from READ-ONLY standby to PRIMARY (Read-Write).
# Locks the NAS SFTP replica directory (chmod 555) so a rebooted zombie VPS cannot overwrite backups.
set -eu

DB_PATH="${FARM_DB_PATH:-/app/data/homestead.db}"
DB_DIR="$(dirname "$DB_PATH")"
MODE_FILE="${APP_MODE_FILE:-$DB_DIR/.runtime_mode}"
REPLICA_DIR="${REPLICA_DIR:-/backups/litestream/homestead}"
CF_DNS_SCRIPT="${CF_DNS_SCRIPT:-/app/failover/cf_dns.py}"
NTFY_URL="${NTFY_URL:-}"
NTFY_TOPIC="${NTFY_TOPIC:-}"
NTFY_TOKEN="${NTFY_TOKEN:-}"

echo "[promote-nas] 1. Running one final standby DB sync before promotion..."
if [ -x /app/litestream/standby-sync.sh ]; then
  /app/litestream/standby-sync.sh --once || true
fi

echo "[promote-nas] 2. Locking SFTP replica directory ($REPLICA_DIR) against zombie VPS writes..."
if [ -d "$REPLICA_DIR" ]; then
  chmod -R a-w "$REPLICA_DIR" || true
fi

echo "[promote-nas] 3. Switching NAS runtime mode to primary (Read-Write)..."
mkdir -p "$DB_DIR"
printf 'primary\n' > "$MODE_FILE"

echo "[promote-nas] 4. Ensuring SQLite WAL mode and appuser write permissions on promoted NAS DB..."
chmod 777 "$DB_DIR"
chmod 666 "$DB_PATH"
sqlite3 "$DB_PATH" "PRAGMA journal_mode=WAL; PRAGMA integrity_check;"
chmod 666 "${DB_PATH}"* 2>/dev/null || true

echo "[promote-nas] 5. Ensuring Cloudflare DNS points to NAS..."
python3 "$CF_DNS_SCRIPT" switch nas

msg="NAS promoted to PRIMARY (Read-Write). SFTP replica locked against zombie VPS. Auto-failback is disabled until failback-vps.sh runs."
echo "[promote-nas] $msg"

if [ -n "$NTFY_URL" ] && [ -n "$NTFY_TOPIC" ]; then
  if [ -n "$NTFY_TOKEN" ]; then
    curl -fsS -H "Authorization: Bearer $NTFY_TOKEN" -H "Title: NAS Promoted to PRIMARY" -H "Priority: urgent" -d "$msg" "${NTFY_URL%/}/${NTFY_TOPIC}" >/dev/null 2>&1 || true
  else
    curl -fsS -H "Title: NAS Promoted to PRIMARY" -H "Priority: urgent" -d "$msg" "${NTFY_URL%/}/${NTFY_TOPIC}" >/dev/null 2>&1 || true
  fi
fi
