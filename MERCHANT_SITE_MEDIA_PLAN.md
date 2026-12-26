# Merchant Site & Inventory Pictures Implementation Plan

Status: Complete — Phases 1–4 shipped (`0.75.0`, `0.76.0`, `0.77.0`, `0.78.0`).
Date: 2026-12-25.

## 1. Prerequisite Baseline

`origin/main` (`e5ec586`, `0.74.0`) already ships these modules and migrations:
- **Farm Stand** (`/shop/{slug}`): `shared/db/migrations/0020_farm_stand_shop_orders.py`, `0021_shop_security_and_access_gates.py`.
- **SKU photos** (`/sku-photo/{sku_id}`): `shared/db/migrations/0022_sku_photos.py`.
- **Merchant sites & site media** (`/f/{slug}`, `/website`, `/site-media/{media_id}`): `shared/db/migrations/0023_merchant_sites.py`.
- **Hero banner styles**: `shared/db/migrations/0024_merchant_site_hero_style.py`.
- **Combination product builds**: `shared/db/migrations/0025_sku_component_builds.py` (PR `#107`, `0.74.0`).

Local `main` is synced to `0.75.0` (`99a391f`), which ships `0026_media_framing_and_zettle_photos.py` and Phase 1. Release `0.76.0` ships `0027_merchant_site_polish_and_growth.py` and Phase 2 (no additional migrations are required for Phases 3–4 unless new fields are added).

### Explicitly Deferred Scope
- Native custom domain Host-header routing and automated TLS (keep path-only `/f/{slug}` and `/shop/{slug}`).
- Multi-photo SKU galleries (keep 1 SKU photo per SKU).
- SKU photos in `/quick-sale` tiles and offline `sw.js` photo caching.
- Bulk filename-to-SKU photo uploader.
- External S3/R2 object storage (keep SQLite BLOBs in `homestead.db` for zero-config Litestream and NAS failover parity).

---

## 2. Locked Architecture Decisions

| Area | Decision |
| --- | --- |
| **Compression & EXIF** | Hybrid client JS (`<canvas>` / `createImageBitmap`) plus server-side `Pillow` in shared `requirements.txt`. Verify `python:3.15-slim` wheels for both `Dockerfile` and `Dockerfile.inventory`. Raw server intake cap: `15 MB`. Server runs `ImageOps.exif_transpose()`, strips all EXIF/GPS metadata, enforces `Image.MAX_IMAGE_PIXELS`, and encodes WebP via iterative quality/dimension reduction (preserving PNG/WebP alpha for logos). |
| **Alignment & Framing** | Shared reusable editor modal (`shared/static/media_editor.js`) with upload-time interactive crop, zoom/pan, and 90° rotate **plus** saved non-destructive `focal_x` (`0–100`), `focal_y` (`0–100`), and `fit_mode` (`cover` \| `contain`). Include click/drag focal-point crosshair, live multi-ratio previews (`1:1`, `4:3`, desktop/mobile hero), and in-place re-alignment without re-uploading. |
| **Storage & Quotas** | Keep SQLite BLOBs in `homestead.db` (`sku_photos` and `merchant_site_media`). Enforce a `50 MB` per-merchant total BLOB quota across both tables. |
| **Zettle Photo Import** | Run automatically during `sync_catalog()` only for SKUs missing a SKU photo and not locked by `local_override=1` (bounded by per-sync count/time budget). Provide a manual "Re-sync Photos" button on `/inventory`. Enforce HTTPS and a strict host allowlist (`*.izettle.com`, `*.zettle.com`). Pipe fetched bytes through the server `Pillow` compressor. |
| **Cross-App Boundary** | Surface active Homestead `/reserve/{slug}` and `/pick/{slug}` drops on `/f/{slug}` strictly via a read-only helper in `shared/bridge.py` and `FARM_BASE_URL`. Never import `homestead.*` from `inventory/`. |

### Slot Resolution & Size Targets

| Slot | Max Edge | Format | Target Size | Hard Stored Cap | Limit |
| --- | --- | --- | --- | --- | --- |
| SKU photo | `1200px` | WebP | `<= 350 KB` | `1 MB` | 1 per SKU |
| Hero banner | `1920px` | WebP | `<= 800 KB` | `2 MB` | 1 per site |
| Gallery photo | `1600px` | WebP | `<= 600 KB` | `1.5 MB` | 6 per site |
| Logo | `512px` | WebP/PNG (alpha preserved) | `<= 250 KB` | `1 MB` | 1 per site |

---

## 3. Schema Migrations (`shared/db/migrations/`)

Follow strict migration rules:
- Append-only numbered files with `VERSION: int`, `NAME: str`, and `upgrade(conn: sqlite3.Connection) -> None`.
- Use individual `conn.execute(...)` calls only (never `conn.executescript(...)`).
- Guard `ALTER TABLE` statements with `PRAGMA table_info(...)` for live production safety.

### `0026_media_framing_and_zettle_photos.py` [SHIPPED — 0.75.0]
- `sku_photos`: add columns:
  - `focal_x REAL NOT NULL DEFAULT 50`
  - `focal_y REAL NOT NULL DEFAULT 50`
  - `fit_mode TEXT NOT NULL DEFAULT 'cover'`
  - `local_override INTEGER NOT NULL DEFAULT 1`
  - `source_url TEXT NOT NULL DEFAULT ''`
  - `byte_size INTEGER NOT NULL DEFAULT 0` (backfill with `UPDATE sku_photos SET byte_size = length(data)`)
- `merchant_site_media`: add columns:
  - `focal_x REAL NOT NULL DEFAULT 50`
  - `focal_y REAL NOT NULL DEFAULT 50`
  - `fit_mode TEXT NOT NULL DEFAULT 'cover'`
  - `alt_text TEXT NOT NULL DEFAULT ''`
  - `byte_size INTEGER NOT NULL DEFAULT 0` (backfill with `UPDATE merchant_site_media SET byte_size = length(data)`)

### `0027_merchant_site_polish_and_growth.py` [SHIPPED — 0.76.0]
- `merchant_sites`: add columns:
  - `preview_limit INTEGER NOT NULL DEFAULT 12`
  - `show_homestead_drops INTEGER NOT NULL DEFAULT 1`
  - `suspended_at TEXT NOT NULL DEFAULT ''`
  - `suspended_reason TEXT NOT NULL DEFAULT ''`
- New table `merchant_site_subscribers`:
  - `id INTEGER PRIMARY KEY`
  - `merchant_id INTEGER NOT NULL`
  - `email TEXT NOT NULL`
  - `name TEXT NOT NULL DEFAULT ''`
  - `unsubscribe_token TEXT NOT NULL`
  - `created_at TEXT NOT NULL`
  - `unsubscribed_at TEXT NOT NULL DEFAULT ''`
  - `UNIQUE(merchant_id, email)`
  - Index on `(merchant_id, unsubscribed_at)`
- New table `merchant_site_daily_stats`:
  - `merchant_id INTEGER NOT NULL`
  - `stat_date TEXT NOT NULL`
  - `site_views INTEGER NOT NULL DEFAULT 0`
  - `shop_clicks INTEGER NOT NULL DEFAULT 0`
  - `contact_submits INTEGER NOT NULL DEFAULT 0`
  - `drop_signups INTEGER NOT NULL DEFAULT 0`
  - `PRIMARY KEY (merchant_id, stat_date)`

---

## 4. Phased Implementation Plan

### Phase 1 — Shared Image Processing, Framing Modal & Media Hardening [COMPLETE — 0.75.0]

1. **Server image pipeline (`requirements.txt`, `shared/media.py`)**
   - Add `Pillow` to shared `requirements.txt`. Verify prebuilt wheel install on `python:3.15-slim` for both `Dockerfile` and `Dockerfile.inventory`.
   - Create `shared/media.py` so both apps can reuse it without violating import boundaries:
     - Bounded stream read: `read(15 * 1024 * 1024 + 1)` and reject files over `15 MB`.
     - Magic-byte check for JPEG, PNG, and WebP (reject SVG, HTML, and unknown formats).
     - Set `Image.MAX_IMAGE_PIXELS` to block decompression bombs.
     - Run `ImageOps.exif_transpose()` for correct orientation, then strip all EXIF/GPS metadata.
     - Resize to slot max edge and run iterative quality/dimension compression to WebP (preserve alpha for `logo` as WebP/PNG) within slot target/hard caps.
     - Provide `check_merchant_media_quota(conn, merchant_id, incoming_bytes, replacing_bytes=0)` enforcing the `50 MB` total BLOB limit across `sku_photos` and `merchant_site_media`.

2. **Shared client framing modal (`shared/static/media_editor.js`, `shared/static/theme.css`, `inventory/static/sw.js`)**
   - Build one reusable JS component supporting:
     - Drag-and-drop dropzone, clipboard paste, and mobile camera capture (`capture="environment"`).
     - Interactive crop, zoom/pan, and 90° rotate controls before upload.
     - Click/drag focal-point crosshair saving normalized `focal_x` and `focal_y` (`0–100`).
     - `fit_mode` toggle (`cover` vs `contain`).
     - Live multi-ratio preview (`1:1` thumb, `4:3` card, desktop/mobile hero strip).
     - Client-side `<canvas>` / `createImageBitmap` compression with white-fill fallback only for opaque JPEG, alpha preservation for logos, and explicit error feedback for unsupported `.heic`/`.heif` files.
     - Disabled Save/Upload button during async compression to prevent submitting raw files.
     - Clear status text after compression (example: `Compressed 6.4 MB → 240 KB WebP`).
   - Place shared modal/cropper styles in `shared/static/theme.css`.
   - Add `/shared-static/media_editor.js` to `SHELL` in `inventory/static/sw.js` and bump `CACHE`.

3. **Integrate into Inventory & Website Admin**
   - Wire `media_editor.js` into `inventory/templates/inventory.html` and `inventory/templates/website_admin.html`.
   - Update `inventory/stock.py`, `inventory/sites.py`, `inventory/routes/inventory.py`, and `inventory/routes/sites.py` to persist `focal_x`, `focal_y`, `fit_mode`, `byte_size`, `local_override`, `source_url`, and `alt_text`.
   - Add in-place framing endpoints:
     - `POST /inventory/sku/{sku_id}/photo-framing` (updates `focal_x`, `focal_y`, `fit_mode`).
     - `POST /website/media/{media_id}/update` (updates `focal_x`, `focal_y`, `fit_mode`, `caption`, `alt_text`, or replaces image bytes in place).
   - Apply inline `object-position: {focal_x}% {focal_y}%` and `object-fit: {fit_mode}` across `/inventory`, `/farm-stand`, `/shop/{slug}`, and `/f/{slug}`.
   - Replace empty dashed SKU thumbnail boxes with deterministic category-colored fallback placeholders.

4. **Media route security & caching headers**
   - Update `GET /sku-photo/{sku_id}` (`inventory/routes/inventory.py`) and `GET /site-media/{media_id}` (`inventory/routes/sites.py`):
     - Add `X-Content-Type-Options: nosniff`.
     - Add `Content-Security-Policy: default-src 'none'`.
     - Support `If-None-Match` and return `304 Not Modified`.
     - On `GET /sku-photo/{sku_id}`, send `immutable` only when query param `v` matches `skus.photo_version`.

5. **Zettle photo sync (`inventory/zettle.py`, `inventory/sync.py`, `inventory/routes/inventory.py`)**
   - Parse Zettle `presentation.imageUrl` and `imageLookupKeys` in `inventory/sync.py`.
   - During `sync_catalog()`, fetch photos only for SKUs with no existing SKU photo and `local_override = 0`, constrained by a per-sync count/time budget.
   - Add `POST /inventory/sync-photos` and a manual "Re-sync Photos" button on `/inventory`.
   - Validate remote image URLs strictly: HTTPS only and host allowlist (`*.izettle.com`, `*.zettle.com`).
   - Run downloaded bytes through `shared/media.py` before storing with `local_override = 0` and `source_url`.
   - Any manual photo upload or replacement sets `local_override = 1` so future syncs never overwrite custom photos.

---

### Phase 2 — Website Admin UX (`/website`) & Super Admin Moderation (`/admin`) [COMPLETE — 0.76.0]

1. **Draft preview**
   - Allow authenticated members of the owning merchant to view `/f/{slug}?preview=1` while `site_enabled = 0`.
   - Render a clear draft preview banner at the top of the page.

2. **Gallery management**
   - Add `POST /website/media/reorder` to persist `sort_order` via move up/down buttons or drag reorder.
   - Add inline editing for `caption` and `alt_text` via `POST /website/media/{media_id}/update`.
   - Support in-place photo replacement and re-framing without deleting the gallery entry.

3. **Prevent unsaved Settings loss**
   - Convert media upload, update, delete, and reorder actions on `/website` to AJAX `fetch` calls that update the DOM in place.
   - Add a dirty-form `beforeunload` warning on the main Settings form.

4. **Fix input `maxlength` mismatches**
   - Align HTML `maxlength` attributes in `website_admin.html` and `site_public.html` with server caps:
     - `contact_email`: `120`
     - `contact_phone`: `40`
     - `tagline`: `240`
     - `announcement_text`: `280`
     - `message`: `4000`

5. **Printable QR code generator**
   - Add a QR code card on `/website` (for `/f/{slug}`) and `/farm-stand` (for `/shop/{slug}`) using `shared/static/qrcode.min.js`.
   - Provide PNG download and a print-ready sign view.

6. **Inquiry inbox upgrades**
   - Add delete endpoint and UI control for inquiries.
   - Add status filter tabs: `all`, `new`, `read`, `replied`, `archived`.
   - Add optional Resend email forwarding to `contact_email` alongside `ntfy`. Reuse the Resend helper pattern from `inventory/routes/auth.py` and skip cleanly when `RESEND_API_KEY` is unset.

7. **Super Admin site moderation (`inventory/routes/admin.py`, `inventory/templates/admin.html`)**
   - Add suspend and unsuspend actions writing `merchant_sites.suspended_at` and `merchant_sites.suspended_reason`.
   - Suspended merchant sites return `404` on public `/f/{slug}` requests (even if `site_enabled = 1`).
   - Display a clear suspension alert banner inside `/website` for the merchant owner.

---

### Phase 3 — Public Storefront Polish (`/f/{slug}` & `/shop/{slug}`) [COMPLETE — 0.77.0]

1. **Unified branding & navigation**
   - Render merchant `display_name`, logo, and theme palette on `/shop/{slug}` (`inventory/templates/shop_public.html`, `inventory/routes/shop.py`).
   - Add a back-link from `/shop/{slug}` to `/f/{slug}` when the merchant site is published.
   - Make `/f/{slug}` product preview cards clickable links to `/shop/{slug}` and display stock badges.
   - Add a `#gallery` navigation link on `/f/{slug}` when gallery photos exist.
   - Fix the footer link (`Powered by Iron Ledger`) to target `https://www.ironcladsystems.dev` instead of `/`.

2. **Expanded product preview**
   - Respect `merchant_sites.preview_limit` (configurable up to `12` SKUs).
   - Add client-side category filter chips on `/f/{slug}`.
   - Add a "View all in Farm Stand" CTA linking to `/shop/{slug}`.

3. **Gallery tap-to-zoom lightbox**
   - Add a lightweight lightbox in `site_public.html` showing the full-size image and caption.
   - Support close button, `Escape`, `ArrowLeft`/`ArrowRight` keyboard navigation, and touch swipe.

4. **Readonly failover parity on `site_public.html`**
   - When `runtime_mode() != 'primary'`, show the readonly standby banner matching `shop_public.html`.
   - Disable contact form and drop-alert submit buttons.
   - Display `mailto:` and `tel:` fallback links when `contact_email` or `contact_phone` is configured.

5. **SEO & social sharing**
   - Add `<link rel="icon">` using the merchant logo when available (fallback to app icon).
   - Add `<link rel="canonical">`.
   - Add `twitter:card` meta tags.
   - Add JSON-LD structured data for `LocalBusiness` and previewed `Offer` items.

6. **Drop-alert mailing list**
   - Add `POST /api/site/{slug}/subscribe` with honeypot check, IP rate limit, and readonly guard.
   - Add `GET /api/site/{slug}/unsubscribe?token=...` matching `unsubscribe_token`.
   - Show active subscribers and a CSV export endpoint (`GET /website/subscribers.csv`) in `/website`.

---

### Phase 4 — Cross-App Homestead Drops, Analytics & Marketing Site [COMPLETE — 0.78.0]

1. **Homestead drops bridge (`shared/bridge.py`)**
   - Add read-only helper `list_public_homestead_drops_for_merchant(conn, merchant_id)`.
   - Query active `batches` owned by users in `merchant_members` where `preorder_enabled = 1` or `picking_slug` is active.
   - Render a "Seasonal Pre-Orders & Picking Drops" section on `/f/{slug}` when `show_homestead_drops = 1`.
   - Link each drop to `{FARM_BASE_URL}/reserve/{slug}` or `{FARM_BASE_URL}/pick/{slug}`.
   - Keep `inventory/` free of `homestead.*` imports.

2. **Privacy-friendly daily counters**
   - Atomically upsert `merchant_site_daily_stats` on:
     - `/f/{slug}` views (skip bots, `?preview=1`, and readonly mode).
     - `/shop/{slug}` referral clicks from `/f/{slug}`.
     - Contact form submissions.
     - Drop-alert signups.
   - Display a 30-day summary card in `/website`. Use zero cookies and zero third-party scripts.

3. **Marketing site update**
   - Update `site/products.html` to feature Hosted Merchant Websites and Farm Stand.

---

## 5. Security, Guardrails & Verification Checklist

### Repository Guardrails (`AGENTS.md`)
- **Import boundaries** (`tests/test_architecture_guardrails.py`): no `homestead.*` imports in `inventory/`, no `inventory.*` imports in `homestead/`, no app imports in `shared/`.
- **Schema ownership** (`tests/test_schema_guardrails.py`): no `CREATE TABLE`, `CREATE INDEX`, or `ALTER TABLE` outside `shared/db/migrations/`.
- **Shared theme** (`tests/test_theme_guardrails.py`): keep `:root` tokens and shared component rules in `shared/static/theme.css` only.
- **Dependency parity**: declare `Pillow` only in `requirements.txt` (used by both `Dockerfile` and `Dockerfile.inventory`).
- **Offline PWA cache**: register `/shared-static/media_editor.js` in `inventory/static/sw.js` and bump `CACHE`.
- **Live link protection**: never alter existing `batches.picking_slug` values or change default picking/pre-order flags.

### Security Checks
- Enforce `limit + 1` streaming reads on every image upload (`15 MB` raw cap).
- Strip EXIF/GPS metadata on all stored images before public serving.
- Reject non-image magic bytes, SVG, HTML, and decompression bombs.
- Validate Zettle image download URLs against HTTPS and `*.izettle.com`/`*.zettle.com`.
- Send `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'` on media endpoints.
- Enforce `merchant_id` scoping on all admin/framing/subscriber/stats queries and CSRF `Origin` checks on mutations.
- Honor `RuntimeModeMiddleware` readonly mode for all mutating endpoints.

### Test Suites to Add or Extend
- `tests/test_media_processing.py` (EXIF/GPS strip, slot caps, alpha preservation, `50 MB` quota, bomb guard, magic bytes, `304`/headers).
- `tests/test_merchant_sites.py` (draft preview, gallery reorder/update, `maxlength`, suspension, lightbox data, readonly mode, SEO/JSON-LD, drop-alert subscribe/unsubscribe/CSV, daily stats).
- `tests/test_zettle_photo_sync.py` (host allowlist, `local_override` lock, missing-only sync, budget cap, manual re-sync).
- `tests/test_homestead_bridge_drops.py` (read-only cross-app query scoping, `show_homestead_drops` toggle).

### Verification Command
```bash
PYTHONPATH=.deps python3 -W ignore -m unittest discover -s tests -t .
```
