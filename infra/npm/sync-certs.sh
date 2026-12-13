#!/usr/bin/env sh
# Optional fallback: sync Let's Encrypt / custom SSL certs from VPS NPM to NAS NPM over SSH.
# Not required if using a 15-year Cloudflare Origin CA certificate on both NPM instances.
set -eu

VPS_SSH_TARGET="${VPS_SSH_TARGET:?Set VPS_SSH_TARGET (e.g. deploy@203.0.113.10)}"
VPS_SSH_PORT="${VPS_SSH_PORT:-22}"
VPS_SSH_KEY="${VPS_SSH_KEY:-./secrets/vps_id_ed25519}"
VPS_NPM_DATA="${VPS_NPM_DATA:-/opt/npm/data}"
NAS_NPM_DATA="${NAS_NPM_DATA:-/srv/npm/data}"
NAS_NPM_CONTAINER="${NAS_NPM_CONTAINER:-nginx-proxy-manager}"

SSH_CMD="ssh -p ${VPS_SSH_PORT} -i ${VPS_SSH_KEY} -o StrictHostKeyChecking=accept-new"

echo "[npm-sync] Syncing letsencrypt and custom_ssl from VPS to NAS..."
rsync -az --delete -e "$SSH_CMD" "${VPS_SSH_TARGET}:${VPS_NPM_DATA}/letsencrypt/" "${NAS_NPM_DATA}/letsencrypt/"
rsync -az --delete -e "$SSH_CMD" "${VPS_SSH_TARGET}:${VPS_NPM_DATA}/custom_ssl/" "${NAS_NPM_DATA}/custom_ssl/"

echo "[npm-sync] Reloading NAS Nginx Proxy Manager..."
docker exec "$NAS_NPM_CONTAINER" nginx -s reload
echo "[npm-sync] Done."
