#!/usr/bin/env sh
# Verified SQLite snapshot archive + smoke-check + optional rclone continuity on NAS.
# Run hourly via cron or a sidecar loop.
set -eu

DB_PATH="${FARM_DB_PATH:-/app/data/homestead.db}"
DB_DIR="$(dirname "$DB_PATH")"
MODE_FILE="${APP_MODE_FILE:-$DB_DIR/.runtime_mode}"
SNAPSHOT_DIR="${SNAPSHOT_DIR:-/backups/snapshots}"
STATUS_JSON="${SNAPSHOT_STATUS_JSON:-/state/snapshot_status.json}"
KEEP_HOURLY="${KEEP_HOURLY:-24}"
KEEP_DAILY="${KEEP_DAILY:-14}"
NTFY_URL="${NTFY_URL:-}"
NTFY_TOPIC="${NTFY_TOPIC:-}"
NTFY_TOKEN="${NTFY_TOKEN:-}"
RCLONE_REMOTE="${RCLONE_REMOTE:-}"

mkdir -p "$SNAPSHOT_DIR/hourly" "$SNAPSHOT_DIR/daily" "$(dirname "$STATUS_JSON")"

notify_err() {
  msg="$1"
  echo "[snapshot-archive] ERROR: $msg" >&2
  if [ -n "$NTFY_URL" ] && [ -n "$NTFY_TOPIC" ]; then
    if [ -n "$NTFY_TOKEN" ]; then
      curl -fsS -H "Authorization: Bearer $NTFY_TOKEN" -H "Title: Farm Snapshot Failed" -H "Priority: high" -d "$msg" "${NTFY_URL%/}/${NTFY_TOPIC}" >/dev/null 2>&1 || true
    else
      curl -fsS -H "Title: Farm Snapshot Failed" -H "Priority: high" -d "$msg" "${NTFY_URL%/}/${NTFY_TOPIC}" >/dev/null 2>&1 || true
    fi
  fi
}

if [ ! -f "$DB_PATH" ]; then
  notify_err "Database file not found at $DB_PATH"
  exit 1
fi

ts="$(date -u +%Y%m%d_%H%M%S)"
day="$(date -u +%Y%m%d)"
raw_snap="$SNAPSHOT_DIR/hourly/homestead_${ts}.db"

if ! sqlite3 "$DB_PATH" ".backup '$raw_snap'"; then
  rm -f "$raw_snap"
  notify_err "sqlite3 .backup failed for $DB_PATH"
  exit 1
fi

integrity="$(sqlite3 "$raw_snap" "PRAGMA integrity_check;" 2>/dev/null || echo "failed")"
if [ "$integrity" != "ok" ]; then
  rm -f "$raw_snap"
  notify_err "PRAGMA integrity_check failed: $integrity"
  exit 1
fi

users_cnt="$(sqlite3 "$raw_snap" "SELECT COUNT(*) FROM users;" 2>/dev/null || echo "-1")"
batches_cnt="$(sqlite3 "$raw_snap" "SELECT COUNT(*) FROM batches;" 2>/dev/null || echo "-1")"
sales_cnt="$(sqlite3 "$raw_snap" "SELECT COUNT(*) FROM sales;" 2>/dev/null || echo "-1")"

gzip -f "$raw_snap"
gz_snap="${raw_snap}.gz"
size_bytes="$(stat -c%s "$gz_snap" 2>/dev/null || stat -f%z "$gz_snap" 2>/dev/null || echo "0")"

# Copy first snapshot of each UTC day into daily/
daily_snap="$SNAPSHOT_DIR/daily/homestead_${day}.db.gz"
if [ ! -f "$daily_snap" ]; then
  cp "$gz_snap" "$daily_snap"
  # If NAS is promoted to primary and RCLONE_REMOTE is configured, keep off-site Google Drive backups flowing.
  mode="${APP_MODE:-readonly}"
  if [ -f "$MODE_FILE" ]; then
    mode="$(tr -d '[:space:]' < "$MODE_FILE")"
  fi
  if [ "$mode" = "primary" ] && [ -n "$RCLONE_REMOTE" ] && command -v rclone >/dev/null 2>&1; then
    rclone copy "$daily_snap" "$RCLONE_REMOTE" || notify_err "NAS rclone upload to $RCLONE_REMOTE failed"
  fi
fi

# Retention pruning
ls -1t "$SNAPSHOT_DIR/hourly"/homestead_*.db.gz 2>/dev/null | tail -n +$((KEEP_HOURLY + 1)) | xargs -r rm -f
ls -1t "$SNAPSHOT_DIR/daily"/homestead_*.db.gz 2>/dev/null | tail -n +$((KEEP_DAILY + 1)) | xargs -r rm -f

now_iso="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
cat > "$STATUS_JSON" <<EOF
{
  "ok": true,
  "timestamp_utc": "$now_iso",
  "latest_file": "$(basename "$gz_snap")",
  "size_bytes": $size_bytes,
  "integrity": "ok",
  "counts": {
    "users": $users_cnt,
    "batches": $batches_cnt,
    "sales": $sales_cnt
  }
}
EOF
echo "[snapshot-archive] OK: $gz_snap (${size_bytes}B, users=$users_cnt, batches=$batches_cnt, sales=$sales_cnt)"
