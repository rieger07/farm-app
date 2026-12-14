#!/usr/bin/env sh
# NAS warm-standby auto-load loop.
# Continuously restores the latest Litestream replica into /app/data/homestead.db
# via atomic POSIX rename whenever the NAS is in readonly mode.
set -eu

DB_PATH="${FARM_DB_PATH:-/app/data/homestead.db}"
DB_DIR="$(dirname "$DB_PATH")"
MODE_FILE="${APP_MODE_FILE:-$DB_DIR/.runtime_mode}"
STAMP_FILE="${REPLICA_STAMP_FILE:-$DB_DIR/.replica_synced_at}"
REPLICA_DIR="${REPLICA_DIR:-/backups/litestream/homestead}"
SYNC_INTERVAL="${STANDBY_SYNC_INTERVAL:-30}"
ONCE="${1:-}"

last_sig=""

sync_once() {
  mode="${APP_MODE:-readonly}"
  if [ -f "$MODE_FILE" ]; then
    mode="$(tr -d '[:space:]' < "$MODE_FILE")"
  fi

  # Safety fence: NEVER overwrite the DB when NAS is promoted to primary (RW) or draining.
  if [ "$mode" = "primary" ] || [ "$mode" = "drain" ]; then
    return 0
  fi

  if [ ! -d "$REPLICA_DIR" ]; then
    echo "[standby-sync] Replica directory $REPLICA_DIR does not exist yet; waiting."
    return 0
  fi

  sig="$(find "$REPLICA_DIR" -type f -exec stat -c '%Y %s %n' {} + 2>/dev/null | sort | sha256sum | awk '{print $1}')"
  if [ -z "$sig" ] || [ "$sig" = "$last_sig" ]; then
    return 0
  fi

  tmp_db="${DB_PATH}.next.$$"
  rm -f "$tmp_db" "${tmp_db}-wal" "${tmp_db}-shm"

  if ! litestream restore -if-replica-exists -o "$tmp_db" "file://${REPLICA_DIR}"; then
    echo "[standby-sync] litestream restore failed; keeping existing DB." >&2
    rm -f "$tmp_db"
    return 1
  fi

  if [ ! -f "$tmp_db" ]; then
    echo "[standby-sync] No replica data found yet."
    return 0
  fi

  check="$(sqlite3 "$tmp_db" 'PRAGMA quick_check;' 2>/dev/null || true)"
  if [ "$check" != "ok" ]; then
    echo "[standby-sync] PRAGMA quick_check failed ($check); discarding restore." >&2
    rm -f "$tmp_db"
    return 1
  fi

  # Switch restored standby copy from WAL to DELETE journal mode so non-root
  # readers (?mode=ro + PRAGMA query_only=ON) never need to create -shm files.
  sqlite3 "$tmp_db" 'PRAGMA journal_mode=DELETE;' >/dev/null
  rm -f "${tmp_db}-wal" "${tmp_db}-shm"

  chmod 644 "$tmp_db"
  mv -f "$tmp_db" "$DB_PATH"
  rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
  date -u +%Y-%m-%dT%H:%M:%SZ > "$STAMP_FILE"
  last_sig="$sig"
  echo "[standby-sync] Restored and swapped $DB_PATH at $(cat "$STAMP_FILE")"
}

if [ "$ONCE" = "--once" ]; then
  sync_once
  exit 0
fi

echo "[standby-sync] Starting NAS standby restore loop (interval=${SYNC_INTERVAL}s)"
while true; do
  sync_once || true
  sleep "$SYNC_INTERVAL"
done
