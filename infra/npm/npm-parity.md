# Nginx Proxy Manager (NPM) TLS & Proxy Parity

Both the VPS and NAS run Nginx Proxy Manager behind Cloudflare Proxy (orange cloud).

## Option 1 (Recommended): Single 15-Year Cloudflare Origin CA Certificate

This removes all certificate syncing and Let's Encrypt renewal race conditions between VPS and NAS.

1. Open **Cloudflare Dashboard -> SSL/TLS -> Origin Server -> Create Certificate**.
2. Add hostnames: `yourdomain.com`, `*.yourdomain.com` (and `*.rieger.page` if shared).
3. Select **15 years** validity and copy the Certificate (`.pem`) and Private Key (`.key`).
4. In **Cloudflare Dashboard -> SSL/TLS -> Overview**, set encryption mode to **Full (Strict)**.
5. In **VPS NPM -> SSL Certificates -> Add SSL Certificate -> Custom**, upload the Origin Cert + Key.
6. Repeat step 5 in **NAS NPM** using the exact same Origin Cert + Key.
7. Assign that certificate to every Proxy Host on both VPS NPM and NAS NPM with **Force SSL** and **HTTP/2 Support** enabled.

## Option 2 (Alternative): Cloudflare DNS-01 on Both NPMs

Use this if you also access the apps over HTTPS directly without Cloudflare Proxy (e.g. split-horizon LAN DNS).

1. Create a scoped Cloudflare API token (`Zone:DNS:Edit`).
2. In both VPS NPM and NAS NPM, request a Let's Encrypt wildcard cert using **Use a DNS Challenge -> Cloudflare**.
3. Both NPMs renew independently via DNS-01 without needing port 80 open.

## Option 3 (Fallback): Rsync Certs from VPS NPM to NAS NPM

If you prefer keeping Let's Encrypt solely on the VPS and mirroring certs to the NAS, run `infra/npm/sync-certs.sh` nightly via cron on the NAS.

## Required Proxy Host Settings (Identical on VPS and NAS)

| Domain | Forward Host:Port | WebSockets | Notes |
| --- | --- | --- | --- |
| Homestead Planner (`app.*`) | `<host>:8501` | On | Allow `/healthz` and `/readyz` without auth |
| Iron Ledger (`inv.*`) | `<host>:8600` | On | Allow `/healthz`, `/readyz`, `/webhooks/stripe` |
| Marketing Site (`www.*`) | `<host>:8080` | Off | Static Nginx container |
| Ops Console (`ops.rieger.page`, NAS only) | `<nas>:8700` | Off | Protect behind Cloudflare Access; bypass Access ONLY for `/api/fence` if VPS polls it |
