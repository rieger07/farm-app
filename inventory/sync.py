"""Zettle sync: connection storage, catalog mirror and purchase import."""

import inspect
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone

import httpx

from inventory import zettle
from shared.crypto import decrypt_token, encrypt_token
from shared.media import check_merchant_media_quota, process_uploaded_image
from inventory.db import get_connection
from inventory.stock import fmt_qty

log = logging.getLogger(__name__)
INITIAL_LOOKBACK_DAYS = 30
OVERLAP_DAYS = 1  # re-read a day of purchases each poll; inserts are idempotent
DEFAULT_AUTO_PHOTO_MAX_DOWNLOADS = 15
DEFAULT_AUTO_PHOTO_TIME_BUDGET_S = 10.0
ZETTLE_LOOKUP_IMAGE_PREFIX = "https://image.izettle.com/productimage/o/"
_SAFE_LOOKUP_KEY_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _now_dt() -> datetime:
    return datetime.utcnow().replace(microsecond=0)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def parse_ts(value: str) -> str:
    """Normalise a Zettle timestamp to naive-UTC ISO seconds."""
    v = str(value).strip().replace("Z", "+00:00")
    if len(v) > 5 and v[-5] in "+-" and v[-3] != ":":
        v = v[:-2] + ":" + v[-2:]  # +0000 -> +00:00
    if "." in v:
        head, rest = v.split(".", 1)
        tz = ""
        for sep in ("+", "-"):
            if sep in rest:
                rest, tz = rest.split(sep, 1)
                tz = sep + tz
                break
        v = head + tz
    dt = datetime.fromisoformat(v)
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return _iso(dt)


# ---- state helpers -------------------------------------------------------

def get_state(conn, merchant_id: int, key: str, default: str | None = None):
    row = conn.execute(
        "SELECT value FROM sync_state WHERE merchant_id = ? AND key = ?",
        (merchant_id, key),
    ).fetchone()
    return row["value"] if row else default


def set_state(conn, merchant_id: int, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO sync_state (merchant_id, key, value) VALUES (?, ?, ?)"
        " ON CONFLICT(merchant_id, key) DO UPDATE SET value = excluded.value",
        (merchant_id, key, value),
    )


# ---- connection ----------------------------------------------------------

def save_connection(merchant_id: int, tokens: dict) -> None:
    expires = _now_dt() + timedelta(seconds=int(tokens.get("expires_in", 7200)))
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO zettle_connections (merchant_id, access_token, refresh_token,"
            " expires_at, scopes, connected_at) VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(merchant_id) DO UPDATE SET access_token = excluded.access_token,"
            " refresh_token = COALESCE(excluded.refresh_token, refresh_token),"
            " expires_at = excluded.expires_at, scopes = excluded.scopes",
            (
                merchant_id,
                encrypt_token(tokens.get("access_token")),
                encrypt_token(tokens.get("refresh_token")),
                _iso(expires),
                zettle.SCOPES,
                _iso(_now_dt()),
            ),
        )
        # Sales before this moment are reported but never touch stock counts.
        if get_state(conn, merchant_id, "stock_tracking_start") is None:
            set_state(conn, merchant_id, "stock_tracking_start", _iso(_now_dt()))
        conn.commit()
    finally:
        conn.close()


def is_connected(merchant_id: int) -> bool:
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT 1 FROM zettle_connections WHERE merchant_id = ?", (merchant_id,)
        ).fetchone() is not None
    finally:
        conn.close()


def connection_status(merchant_id: int) -> dict:
    conn = get_connection()
    try:
        return {
            "connected": conn.execute(
                "SELECT 1 FROM zettle_connections WHERE merchant_id = ?", (merchant_id,)
            ).fetchone() is not None,
            "last_sync": get_state(conn, merchant_id, "last_sync_at"),
            "last_error": get_state(conn, merchant_id, "last_error") or "",
        }
    finally:
        conn.close()


def _valid_token(merchant_id: int, http: httpx.Client | None) -> str:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT access_token, refresh_token, expires_at FROM zettle_connections"
            " WHERE merchant_id = ?",
            (merchant_id,),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise zettle.ZettleError("Zettle is not connected.")
    if row["expires_at"] and row["expires_at"] > _iso(_now_dt() + timedelta(seconds=60)):
        return decrypt_token(row["access_token"])
    tokens = zettle.refresh_access_token(decrypt_token(row["refresh_token"]), http)
    save_connection(merchant_id, tokens)
    return tokens["access_token"]


# ---- product photos ------------------------------------------------------

def _image_url_from_presentation(obj: object) -> str | None:
    if not isinstance(obj, dict):
        return None
    pres = obj.get("presentation")
    if not isinstance(pres, dict):
        return None
    raw_url = pres.get("imageUrl")
    if not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if not candidate:
        return None
    if zettle.is_allowed_zettle_image_url(candidate):
        return candidate
    log.warning("Ignoring disallowed Zettle image URL: %r", candidate)
    return None


def _image_url_from_lookup_keys(keys: object) -> str | None:
    if not isinstance(keys, (list, tuple)):
        return None
    for raw_key in keys:
        if not isinstance(raw_key, str):
            continue
        key = raw_key.strip()
        if not key or ".." in key or key in (".", ".."):
            continue
        if not _SAFE_LOOKUP_KEY_RE.fullmatch(key):
            continue
        candidate = f"{ZETTLE_LOOKUP_IMAGE_PREFIX}{key}"
        if zettle.is_allowed_zettle_image_url(candidate):
            return candidate
    return None


def extract_zettle_image_url(product: dict, variant: dict | None = None) -> str | None:
    """Extract and validate a Zettle product/variant image URL."""
    for obj in (variant, product):
        url = _image_url_from_presentation(obj)
        if url:
            return url
    for obj in (variant, product):
        if isinstance(obj, dict):
            url = _image_url_from_lookup_keys(obj.get("imageLookupKeys"))
            if url:
                return url
    return None


def _collect_product_image_urls(products: list[dict]) -> dict[tuple[str, str], str]:
    urls: dict[tuple[str, str], str] = {}
    for p in products or []:
        if not isinstance(p, dict):
            continue
        puid = p.get("uuid", "")
        if not puid:
            continue
        for v in p.get("variants") or [{}]:
            if not isinstance(v, dict):
                continue
            vuid = v.get("uuid", "") or ""
            url = extract_zettle_image_url(p, v)
            if url:
                urls[(puid, vuid)] = url
    return urls


def _call_download_zettle_image(
    url: str,
    *,
    timeout: float,
    http: httpx.Client | None,
) -> bytes:
    fn = zettle.download_zettle_image
    if http is not None:
        side_effect = getattr(fn, "side_effect", None)
        target = side_effect if callable(side_effect) else fn
        try:
            params = inspect.signature(target).parameters
        except (TypeError, ValueError):
            params = {}
        if "http" in params:
            return fn(url, timeout=timeout, http=http)
    return fn(url, timeout=timeout)


def _store_synced_sku_photo(
    conn,
    merchant_id: int,
    sku_id: int,
    raw_bytes: bytes,
    source_url: str,
    *,
    allow_replace_non_override: bool = False,
) -> bool:
    """Validate, compress, quota-check, and store a Zettle-synced SKU photo.

    Returns True when written, False if skipped to preserve an existing or locally
    overridden photo.
    """
    existing = conn.execute(
        "SELECT local_override, byte_size, COALESCE(length(data), 0) AS data_len"
        " FROM sku_photos WHERE sku_id = ? AND merchant_id = ?",
        (sku_id, merchant_id),
    ).fetchone()
    if existing is not None:
        if int(existing["local_override"] if existing["local_override"] is not None else 1) == 1:
            return False
        if not allow_replace_non_override:
            return False
        replacing_bytes = int(existing["byte_size"] or existing["data_len"] or 0)
    else:
        replacing_bytes = 0

    content_type, compressed = process_uploaded_image(raw_bytes, "sku")
    byte_size = len(compressed)
    check_merchant_media_quota(
        conn,
        merchant_id,
        byte_size,
        replacing_bytes=replacing_bytes,
    )

    now = _iso(_now_dt())
    if allow_replace_non_override:
        cur = conn.execute(
            "INSERT INTO sku_photos"
            " (sku_id, merchant_id, content_type, data, updated_at,"
            "  focal_x, focal_y, fit_mode, local_override, source_url, byte_size)"
            " VALUES (?, ?, ?, ?, ?, 50, 50, 'cover', 0, ?, ?)"
            " ON CONFLICT(sku_id) DO UPDATE SET"
            "  content_type = excluded.content_type,"
            "  data = excluded.data,"
            "  updated_at = excluded.updated_at,"
            "  focal_x = excluded.focal_x,"
            "  focal_y = excluded.focal_y,"
            "  fit_mode = excluded.fit_mode,"
            "  local_override = 0,"
            "  source_url = excluded.source_url,"
            "  byte_size = excluded.byte_size"
            " WHERE sku_photos.merchant_id = excluded.merchant_id"
            "   AND sku_photos.local_override = 0",
            (sku_id, merchant_id, content_type, compressed, now, source_url, byte_size),
        )
    else:
        cur = conn.execute(
            "INSERT INTO sku_photos"
            " (sku_id, merchant_id, content_type, data, updated_at,"
            "  focal_x, focal_y, fit_mode, local_override, source_url, byte_size)"
            " VALUES (?, ?, ?, ?, ?, 50, 50, 'cover', 0, ?, ?)"
            " ON CONFLICT(sku_id) DO NOTHING",
            (sku_id, merchant_id, content_type, compressed, now, source_url, byte_size),
        )

    if cur.rowcount == 0:
        return False

    conn.execute(
        "UPDATE skus SET photo_version = ? WHERE id = ? AND merchant_id = ?",
        (secrets.token_hex(4), sku_id, merchant_id),
    )
    return True


def _sync_photos_for_products(
    merchant_id: int,
    image_urls_by_key: dict[tuple[str, str], str],
    *,
    http: httpx.Client | None = None,
    max_downloads: int = DEFAULT_AUTO_PHOTO_MAX_DOWNLOADS,
    time_budget_s: float = DEFAULT_AUTO_PHOTO_TIME_BUDGET_S,
    replace_stale_non_override: bool = False,
) -> dict[str, int]:
    """Download and store missing (or stale non-override) Zettle SKU photos within budget."""
    counts = {"imported": 0, "skipped": 0, "failed": 0, "remaining": 0}

    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT s.id AS sku_id, s.zettle_product_uuid, s.zettle_variant_uuid,"
            " sp.sku_id AS photo_sku_id, sp.local_override, sp.source_url,"
            " COALESCE(length(sp.data), 0) AS data_len"
            " FROM skus s"
            " LEFT JOIN sku_photos sp ON sp.sku_id = s.id AND sp.merchant_id = s.merchant_id"
            " WHERE s.merchant_id = ? AND s.active = 1"
            " ORDER BY s.id ASC",
            (merchant_id,),
        ).fetchall()
    finally:
        conn.close()

    candidates: list[tuple[int, str, bool]] = []
    for row in rows:
        key = (row["zettle_product_uuid"] or "", row["zettle_variant_uuid"] or "")
        url = image_urls_by_key.get(key)
        if not url:
            counts["skipped"] += 1
            continue

        has_photo = row["photo_sku_id"] is not None
        if not has_photo:
            candidates.append((int(row["sku_id"]), url, False))
            continue

        local_override = int(row["local_override"] if row["local_override"] is not None else 1)
        if local_override == 1:
            counts["skipped"] += 1
            continue

        if not replace_stale_non_override:
            counts["skipped"] += 1
            continue

        data_len = int(row["data_len"] or 0)
        stored_url = str(row["source_url"] or "")
        if data_len == 0 or stored_url != url:
            candidates.append((int(row["sku_id"]), url, True))
        else:
            counts["skipped"] += 1

    if not candidates:
        return counts

    max_dl = max(0, int(max_downloads))
    budget_s = max(0.0, float(time_budget_s))
    started = time.monotonic()
    attempts = 0

    for idx, (sku_id, url, allow_replace) in enumerate(candidates):
        elapsed = time.monotonic() - started
        if attempts >= max_dl or elapsed >= budget_s:
            counts["remaining"] = len(candidates) - idx
            break

        remaining_time = budget_s - elapsed
        req_timeout = min(8.0, max(0.1, remaining_time))
        attempts += 1
        try:
            raw_bytes = _call_download_zettle_image(url, timeout=req_timeout, http=http)
            conn = get_connection()
            try:
                stored = _store_synced_sku_photo(
                    conn,
                    merchant_id,
                    sku_id,
                    raw_bytes,
                    url,
                    allow_replace_non_override=allow_replace,
                )
                conn.commit()
            finally:
                conn.close()
            if stored:
                counts["imported"] += 1
            else:
                counts["skipped"] += 1
        except Exception as exc:  # noqa: BLE001 - never fail sync on one bad photo
            log.warning(
                "Zettle photo sync failed for merchant=%s sku=%s: %s",
                merchant_id,
                sku_id,
                exc,
            )
            counts["failed"] += 1

    return counts


def sync_missing_zettle_photos(
    merchant_id: int,
    *,
    max_downloads: int = 40,
    time_budget_s: float = 20.0,
    http: httpx.Client | None = None,
) -> dict[str, int]:
    """Fetch Zettle products and import missing or stale non-override SKU photos."""
    own_http = http is None
    client_http = http or httpx.Client(timeout=30)
    try:
        api = zettle.ZettleClient(_valid_token(merchant_id, client_http), client_http)
        products = api.products()
        image_urls = _collect_product_image_urls(products)
        return _sync_photos_for_products(
            merchant_id,
            image_urls,
            http=http,
            max_downloads=max_downloads,
            time_budget_s=time_budget_s,
            replace_stale_non_override=True,
        )
    finally:
        if own_http:
            client_http.close()


# ---- catalog -------------------------------------------------------------

def sync_catalog(
    merchant_id: int,
    api: zettle.ZettleClient,
    *,
    max_photo_downloads: int = DEFAULT_AUTO_PHOTO_MAX_DOWNLOADS,
    photo_time_budget_s: float = DEFAULT_AUTO_PHOTO_TIME_BUDGET_S,
) -> int:
    products = api.products()
    now = _iso(_now_dt())
    seen = set()
    image_urls_by_key: dict[tuple[str, str], str] = {}
    conn = get_connection()
    try:
        for p in products:
            category = (p.get("category") or {}).get("name", "") if isinstance(
                p.get("category"), dict) else ""
            for v in p.get("variants") or [{}]:
                puid, vuid = p.get("uuid", ""), v.get("uuid", "") or ""
                if not puid:
                    continue
                price = v.get("price") or {}
                vname = v.get("name") or ""
                if vname == p.get("name"):
                    vname = ""
                unit_name = str(p.get("unitName") or v.get("unitName") or "").strip().lower()
                default_mode = "lb_stock_lb" if unit_name in ("lb", "lbs", "pound", "pounds") else "unit"
                raw_cost = v.get("costPrice")
                zettle_cost_cents = (
                    max(0, int(raw_cost["amount"]))
                    if isinstance(raw_cost, dict) and raw_cost.get("amount") not in (None, "")
                    else None
                )
                conn.execute(
                    "INSERT INTO skus (merchant_id, zettle_product_uuid, zettle_variant_uuid,"
                    " name, variant_name, sku_code, category, price_cents, currency, active,"
                    " sell_mode, zettle_cost_cents, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)"
                    " ON CONFLICT(merchant_id, zettle_product_uuid, zettle_variant_uuid)"
                    " DO UPDATE SET name = excluded.name, variant_name = excluded.variant_name,"
                    " sku_code = excluded.sku_code, category = excluded.category,"
                    " price_cents = excluded.price_cents, currency = excluded.currency,"
                    " active = 1, zettle_cost_cents = excluded.zettle_cost_cents,"
                    " updated_at = excluded.updated_at",
                    (
                        merchant_id, puid, vuid, p.get("name", "Unnamed"), vname,
                        v.get("sku") or "", category, int(price.get("amount") or 0),
                        price.get("currencyId") or "USD", default_mode, zettle_cost_cents, now,
                    ),
                )
                seen.add((puid, vuid))
                img_url = extract_zettle_image_url(p, v)
                if img_url:
                    image_urls_by_key[(puid, vuid)] = img_url
        if seen:  # never wipe the catalog on an empty response
            for r in conn.execute(
                "SELECT id, zettle_product_uuid, zettle_variant_uuid FROM skus"
                " WHERE merchant_id = ? AND active = 1", (merchant_id,)
            ).fetchall():
                if (r["zettle_product_uuid"], r["zettle_variant_uuid"]) not in seen:
                    conn.execute("UPDATE skus SET active = 0 WHERE id = ?", (r["id"],))
        conn.commit()
    finally:
        conn.close()

    if image_urls_by_key and max_photo_downloads > 0 and photo_time_budget_s > 0:
        try:
            _sync_photos_for_products(
                merchant_id,
                image_urls_by_key,
                http=getattr(api, "_custom_http", None),
                max_downloads=max_photo_downloads,
                time_budget_s=photo_time_budget_s,
                replace_stale_non_override=False,
            )
        except Exception:  # noqa: BLE001 - photo sync must never fail catalog sync
            log.exception("Zettle auto photo sync failed for merchant %s", merchant_id)

    return len(seen)


# ---- purchases -----------------------------------------------------------

def _payment_type(purchase: dict) -> str:
    types = [str(p.get("type", "")).upper() for p in purchase.get("payments") or []]
    if any("VENMO" in t for t in types):
        return "venmo"
    if any("PAYPAL" in t for t in types):
        return "paypal"
    if any("CASH" in t for t in types):
        return "cash"
    if any("CARD" in t for t in types):
        return "card"
    return types[0].lower() if types else ""


def import_purchase(conn, merchant_id: int, purchase: dict, tracking_start: str) -> bool:
    """Insert one purchase. Returns False if it was already imported."""
    uuid = purchase.get("purchaseUUID") or purchase.get("purchaseUuid")
    if not uuid:
        return False
    if conn.execute(
        "SELECT 1 FROM sales WHERE merchant_id = ? AND source = 'zettle' AND external_id = ?",
        (merchant_id, uuid),
    ).fetchone():
        return False

    occurred = parse_ts(purchase.get("timestamp"))
    refund = bool(purchase.get("refund"))
    total = int(purchase.get("amount") or 0)
    if refund and total > 0:
        total = -total
    now = _iso(_now_dt())
    cur = conn.execute(
        "INSERT INTO sales (merchant_id, source, external_id, occurred_at, total_cents,"
        " status, payment_type, created_at) VALUES (?, 'zettle', ?, ?, ?, ?, ?, ?)",
        (merchant_id, uuid, occurred, total, "refunded" if refund else "completed",
         _payment_type(purchase), now),
    )
    from inventory.cogs import snapshot_sku_unit_cost_mills

    sale_id = int(cur.lastrowid)
    for line in purchase.get("products") or []:
        qty = fmt_qty(float(line.get("quantity") or 1))
        sku = conn.execute(
            "SELECT id, sell_mode, item_type FROM skus WHERE merchant_id = ? AND zettle_product_uuid = ?"
            " AND zettle_variant_uuid = ?",
            (merchant_id, line.get("productUuid", ""), line.get("variantUuid") or ""),
        ).fetchone()
        label = line.get("name") or "Item"
        if line.get("variantName"):
            label += f" · {line['variantName']}"
        is_fee = sku and (sku["item_type"] == "fee")
        unit_cost_mills = (
            snapshot_sku_unit_cost_mills(conn, merchant_id, sku["id"])
            if (sku and not is_fee and not refund)
            else None
        )
        item = conn.execute(
            "INSERT INTO sale_items (sale_id, sku_id, name_snapshot, quantity,"
            " unit_price_cents, unit_cost_mills) VALUES (?, ?, ?, ?, ?, ?)",
            (sale_id, sku["id"] if sku else None, label, qty,
             int(line.get("unitPrice") or 0), unit_cost_mills),
        )
        # Refunds are reported only. Whether a returned jar goes back on the
        # shelf is a human call, so the merchant makes it with a manual adjustment.
        if sku and not is_fee and not refund and occurred >= tracking_start:
            stock_delta = -1 if sku["sell_mode"] == "lb_stock_unit" else -qty
            conn.execute(
                "INSERT INTO stock_ledger (merchant_id, sku_id, delta, reason,"
                " sale_item_id, created_at) VALUES (?, ?, ?, 'sale', ?, ?)",
                (merchant_id, sku["id"], stock_delta, int(item.lastrowid), now),
            )
    return True


def sync_purchases(merchant_id: int, api: zettle.ZettleClient) -> int:
    conn = get_connection()
    try:
        cursor = get_state(conn, merchant_id, "purchases_cursor")
        if cursor:
            start = _iso(datetime.fromisoformat(cursor) - timedelta(days=OVERLAP_DAYS))
        else:
            start = _iso(_now_dt() - timedelta(days=INITIAL_LOOKBACK_DAYS))
        tracking_start = get_state(conn, merchant_id, "stock_tracking_start") or _iso(_now_dt())
        added, newest = 0, cursor or ""
        for purchase in api.purchases(start):
            if import_purchase(conn, merchant_id, purchase, tracking_start):
                added += 1
            ts = parse_ts(purchase.get("timestamp"))
            newest = max(newest, ts)
        if newest:
            set_state(conn, merchant_id, "purchases_cursor", newest)
        conn.commit()
        return added
    finally:
        conn.close()


def sync_merchant(merchant_id: int, http: httpx.Client | None = None) -> dict:
    """Run a full sync for one merchant, recording success or the error."""
    result = {"products": 0, "purchases": 0, "error": ""}
    try:
        api = zettle.ZettleClient(_valid_token(merchant_id, http), http)
        result["products"] = sync_catalog(merchant_id, api)
        result["purchases"] = sync_purchases(merchant_id, api)
    except Exception as exc:  # noqa: BLE001 - surfaced to the settings page
        log.exception("Zettle sync failed for merchant %s", merchant_id)
        result["error"] = str(exc) or exc.__class__.__name__
    conn = get_connection()
    try:
        set_state(conn, merchant_id, "last_error", result["error"])
        if not result["error"]:
            set_state(conn, merchant_id, "last_sync_at", _iso(_now_dt()))
        conn.commit()
    finally:
        conn.close()
    return result


def sync_all() -> None:
    conn = get_connection()
    try:
        ids = [r["merchant_id"] for r in conn.execute(
            "SELECT merchant_id FROM zettle_connections").fetchall()]
    finally:
        conn.close()
    for mid in ids:
        sync_merchant(mid)
