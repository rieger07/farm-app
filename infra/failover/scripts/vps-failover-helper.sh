#!/usr/bin/env sh
# Restricted forced-command helper installed on the VPS at /root/failover-helper.sh.
# Invoked via /home/deploy/.ssh/authorized_keys:
#   command="sudo /root/failover-helper.sh",restrict ssh-ed25519 <NAS_PUBKEY> nas-failover
# Requires in /etc/sudoers.d/deploy-failover:
#   Defaults:deploy env_keep += "SSH_ORIGINAL_COMMAND"
#   deploy ALL=(root) NOPASSWD: /root/failover-helper.sh
set -eu

VPS_DATA_DIR="${VPS_DATA_DIR:-/root/volumes/farm}"
VPS_COMPOSE_DIR="${VPS_COMPOSE_DIR:-/root/docker}"
VPS_HEALTH_URL="${VPS_HEALTH_URL:-http://127.0.0.1:8501/healthz}"

cmd="${SSH_ORIGINAL_COMMAND:-}"
set -- $cmd
verb="${1:-}"
arg1="${2:-}"

case "$verb" in
  drain)
    printf 'drain\n' > "${VPS_DATA_DIR}/.runtime_mode"
    echo "[vps-helper] mode=drain"
    ;;
  inflight)
    python3 -c "import json,urllib.request; d=json.loads(urllib.request.urlopen('${VPS_HEALTH_URL}',timeout=3).read()); print(d.get('in_flight',0))" 2>/dev/null || echo "0"
    ;;
  checkpoint)
    sqlite3 "${VPS_DATA_DIR}/homestead.db" "PRAGMA wal_checkpoint(TRUNCATE);"
    echo "[vps-helper] wal_checkpoint done"
    ;;
  prepare-failback)
    printf 'drain\n' > "${VPS_DATA_DIR}/.runtime_mode"
    (cd "${VPS_COMPOSE_DIR}" && docker compose stop litestream || true)
    echo "[vps-helper] prepared for failback"
    ;;
  receive-db)
    # Validate strict 64-char hex SHA-256
    case "$arg1" in
      *[!0-9a-fA-F]*|"")
        echo "[vps-helper] Invalid sha256 argument." >&2
        exit 2
        ;;
    esac
    if [ "${#arg1}" -ne 64 ]; then
      echo "[vps-helper] Invalid sha256 length." >&2
      exit 2
    fi
    db="${VPS_DATA_DIR}/homestead.db"
    incoming="${db}.incoming"
    rm -f "$incoming"
    cat > "$incoming"
    actual_sha="$(sha256sum "$incoming" | awk '{print $1}')"
    if [ "$actual_sha" != "$arg1" ]; then
      rm -f "$incoming"
      echo "[vps-helper] SHA-256 mismatch: expected=$arg1 actual=$actual_sha" >&2
      exit 1
    fi
    check="$(sqlite3 "$incoming" 'PRAGMA integrity_check;')"
    if [ "$check" != "ok" ]; then
      rm -f "$incoming"
      echo "[vps-helper] PRAGMA integrity_check failed: $check" >&2
      exit 1
    fi
    if [ -f "$db" ]; then
      chown --reference="$db" "$incoming" 2>/dev/null || true
      chmod --reference="$db" "$incoming" 2>/dev/null || true
    fi
    mv -f "$incoming" "$db"
    rm -f "${db}-wal" "${db}-shm"
    rm -rf "${VPS_DATA_DIR}/.homestead.db-litestream"
    echo "[vps-helper] DB replaced and verified (sha256=$actual_sha)"
    ;;
  promote)
    printf 'primary\n' > "${VPS_DATA_DIR}/.runtime_mode"
    (cd "${VPS_COMPOSE_DIR}" && docker compose start litestream || true)
    echo "[vps-helper] mode=primary, litestream started"
    ;;
  *)
    echo "[vps-helper] Rejected command: ${verb:-<empty>}" >&2
    exit 1
    ;;
esac
