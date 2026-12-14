# VPS-to-NAS Failover & Observability Runbook

## 1. One-Time Setup

### A. Encryption Key Parity (Required)
Set the **exact same** `INVENTORY_SECRET_KEY` in both VPS `.env` and NAS `.env` (or copy `/app/data/.inventory_key` from VPS to NAS). Without this, encrypted Zettle, Google Drive, and ntfy tokens will fail decryption on the NAS.

### B. Private WireGuard Link (VPS -> Pi -> Synology NAS) & Restricted SFTP User
Avoid exposing Synology SSH publicly:
1. Add the VPS as a plain `wireguard-tools` (`wg-quick`) peer on your Raspberry Pi WireGuard server with `PersistentKeepalive = 25`.
2. Scope VPS `AllowedIPs` strictly to `<wg-subnet>, <nas-lan-ip>/32` (never `0.0.0.0/0`).
3. On the Pi, firewall the VPS peer so it can reach only `<nas-lan-ip>` ports `22` (SFTP) and `8700` (Ops fence API).
4. Keep NAS -> VPS SSH (`VPS_SSH_TARGET`) on the VPS public IP so Synology requires zero WireGuard install or static routes.
5. Lock down the NAS -> VPS key on the VPS using `infra/failover/scripts/vps-failover-helper.sh`:
   - Copy `vps-failover-helper.sh` to `/root/failover-helper.sh` (`chmod 700 /root/failover-helper.sh`).
   - Add to `/etc/sudoers.d/deploy-failover`:
     ```text
     Defaults:deploy env_keep += "SSH_ORIGINAL_COMMAND"
     deploy ALL=(root) NOPASSWD: /root/failover-helper.sh
     ```
   - Add to `/home/deploy/.ssh/authorized_keys`:
     ```text
     command="sudo /root/failover-helper.sh",restrict ssh-ed25519 <NAS_VPS_PUBKEY> nas-failover
     ```

Create a key-only SFTP user `farm-replica` on the NAS chrooted to `/srv/farm-backups`:
```text
Match User farm-replica
    ChrootDirectory /srv/farm-backups
    ForceCommand internal-sftp
    AllowTcpForwarding no
    X11Forwarding no
```
Create `/srv/farm-backups/litestream/homestead` owned by `farm-replica`. Place the matching private key on the VPS at `infra/secrets/nas_sftp_id_ed25519` (`chmod 600`).

### C. Cloudflare API Token & Origin Cert
1. Create a Cloudflare API token with **Zone -> DNS -> Edit** for your zone only.
2. Follow [npm-parity.md](./npm/npm-parity.md) to install one 15-year Cloudflare Origin CA wildcard certificate on both VPS NPM and NAS NPM (Cloudflare SSL mode: **Full (Strict)**).

### D. Start Stacks
- **VPS:** `cp infra/.env.vps.example infra/.env && docker compose -f infra/docker-compose.vps.yml up -d`
- **NAS:** `cp infra/.env.nas.example infra/.env && docker compose -f infra/docker-compose.nas.yml up -d`

### E. Existing VPS `rclone` -> Google Drive Backup
Keep your daily 30-day `rclone` job as cold off-site DR. Ensure the VPS cron creates a safe snapshot before uploading:
```sh
sqlite3 /var/lib/docker/volumes/farm-app_farm-data/_data/homestead.db ".backup '/tmp/homestead_gdrive.db'"
rclone copy /tmp/homestead_gdrive.db gdrive:farm-backups/
rm -f /tmp/homestead_gdrive.db
```

---

## 2. Normal Operations & Dashboards

- **Ops Console (NAS `:8700` -> `ops.rieger.page`):** Shows live Cloudflare active primary (`VPS` vs `NAS`), node health, schema versions, replication lag, snapshot row counts, and guarded Failover/Promote/Failback buttons.
- **Uptime Kuma (NAS `:3001`):** External/internal monitors + `ntfy` alerts.
- **Beszel (NAS `:8090`):** Lightweight CPU, RAM, disk, and Docker container metrics for both VPS and NAS.
- **Dozzle (NAS `:8888`):** Live container logs.

---

## 3. Failover & Failback Procedures

1. **Automatic Failover (VPS Down > 60s):** Watchdog verifies NAS internet and two-path VPS failure, switches Cloudflare `A` records to NAS in `readonly` mode, and sends an urgent `ntfy` alert.
2. **Planned Maintenance Drain:** Click **Drain VPS -> NAS (Read-Only)** in Ops Console (or run `infra/failover/scripts/drain.sh`).
3. **Prolonged Outage (Enable Writes on NAS):** In Ops Console, type `PROMOTE` and click **Promote NAS -> Read-Write** (locks NAS SFTP replica directory against zombie VPS writes and pauses VPS Zettle polling via `/api/fence`).
4. **Failback to VPS:**
   - If NAS stayed **Read-Only**: click **Failback -> VPS (from Read-Only)** once VPS `/readyz` is green.
   - If NAS was **Promoted to Read-Write**: type `FAILBACK` and click **Sync & Failback -> VPS (from RW)** (drains NAS, pushes verified DB over SSH, rotates Litestream generation, promotes VPS, switches DNS, demotes NAS to `readonly`).

---

## 4. Quarterly Game-Day Drill (10 Minutes)

1. Confirm `ops-dashboard` shows `Active Primary: VPS`, green replica lag (< 60s), and `integrity: ok` snapshot.
2. Click **Drain VPS -> NAS (Read-Only)**. Verify amber Read-Only banner appears on both apps and a form submit is blocked cleanly.
3. Click **Failback -> VPS (from Read-Only)** and set VPS `/app/data/.runtime_mode` back to `primary`.
4. Confirm `Active Primary: VPS` and normal writes resume.
