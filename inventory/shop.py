"""Public Farm Stand storefront settings, atomic hold orders, and fulfillment."""

from __future__ import annotations

from datetime import datetime, timedelta
import hmac
import math
import re
import secrets
import sqlite3

from inventory.cogs import snapshot_sku_unit_cost_mills
from inventory.db import get_connection
from inventory.stock import fmt_qty
from shared.bridge import (
    is_known_workspace_customer,
    normalize_phone_digits,
    notify_merchant_ntfy_async,
)
from shared.db import is_demo_request
from shared.media import clamp_focal, normalize_fit_mode


SHOP_PAYMENT_METHODS = ("venmo", "paypal", "cash")
STAFF_PAYMENT_METHODS = ("cash", "venmo", "paypal", "card", "check")
SHOP_ACCESS_MODES = ("open", "pin", "known_customers")
SHOP_SITE_THEMES = ("meadow", "barnwood", "slate", "harvest")
PROMO_KINDS = ("", "featured", "hot_deal")
MAX_PROMO_BADGE_LEN = 32
SHOP_ACCESS_MODE_LABELS = {
    "open": "Open Stand (Anyone with link)",
    "pin": "Shared Farm Stand PIN",
    "known_customers": "Known Customers Only (Phone or Email on file)",
}
_ORDER_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_SLUG_RE = re.compile(r"^[a-z0-9-]+$")
_DEFAULT_MARKET_LABEL = "Next Farmers Market"


def _is_valid_email(value: str) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    if value.count("@") != 1:
        return False
    local, domain = value.split("@", 1)
    if not local or not domain or "." not in domain:
        return False
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return False
    return True


class ShopAccessDeniedError(PermissionError):
    """Raised when a buyer fails the storefront PIN or known-customer gate."""


class TooManyHoldsError(ValueError):
    """Raised when a buyer or IP already reached the open unpaid hold cap."""


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def slugify_shop_name(name: str) -> str:
    """Turn a merchant name into a URL-safe lowercase hyphenated slug."""
    raw = str(name or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)[:60].strip("-")
    return slug or "farm-stand"


def _effective_market_label(raw: str | None) -> str:
    txt = str(raw or "").strip()
    return txt if txt else _DEFAULT_MARKET_LABEL


def build_sku_promo_fields(
    price_cents: int,
    promo_kind: str | None = "",
    promo_badge: str | None = "",
    promo_price_cents: int | None = None,
) -> dict:
    """Compute normalized promotion badge and effective deal pricing for a SKU."""
    base_price = int(price_cents or 0)
    raw_kind = str(promo_kind or "").strip().lower()
    kind = raw_kind if raw_kind in PROMO_KINDS else ""
    badge = str(promo_badge or "").strip()[:MAX_PROMO_BADGE_LEN]
    if kind == "hot_deal":
        badge_display = badge or "Hot Deal"
    elif kind == "featured":
        badge_display = badge or "Featured"
    else:
        badge_display = ""

    parsed_promo_price: int | None
    if promo_price_cents is None or promo_price_cents == "":
        parsed_promo_price = None
    else:
        try:
            parsed_promo_price = int(promo_price_cents)
        except (TypeError, ValueError):
            parsed_promo_price = None

    if (
        kind in ("featured", "hot_deal")
        and parsed_promo_price is not None
        and 0 <= parsed_promo_price < base_price
    ):
        effective_price_cents = parsed_promo_price
    else:
        effective_price_cents = base_price

    has_deal_price = effective_price_cents < base_price
    discount_pct = (
        int(round((base_price - effective_price_cents) * 100 / base_price))
        if (has_deal_price and base_price > 0)
        else 0
    )
    return {
        "promo_kind": kind,
        "promo_badge": badge,
        "promo_badge_display": badge_display,
        "promo_price_cents": parsed_promo_price,
        "promo_price_dollars": (
            round(parsed_promo_price / 100.0, 2)
            if parsed_promo_price is not None
            else None
        ),
        "effective_price_cents": effective_price_cents,
        "effective_price_dollars": round(effective_price_cents / 100.0, 2),
        "has_deal_price": has_deal_price,
        "discount_pct": discount_pct,
    }


def _settings_from_row(row: sqlite3.Row | dict) -> dict:
    market_label = str(row["shop_market_label"] or "").strip()
    raw_mode = str(row["shop_access_mode"] or "open").strip().lower()
    access_mode = raw_mode if raw_mode in SHOP_ACCESS_MODES else "open"
    access_pin = str(row["shop_access_pin"] or "").strip()
    max_holds_raw = row["shop_max_open_holds"]
    max_holds = max(1, int(max_holds_raw if max_holds_raw is not None else 3))
    expiry_raw = row["shop_hold_expiry_hours"]
    expiry_hours = max(0, int(expiry_raw if expiry_raw is not None else 24))
    return {
        "merchant_id": int(row["id"]),
        "merchant_name": str(row["name"] or "").strip(),
        "shop_enabled": bool(row["shop_enabled"]),
        "shop_slug": str(row["shop_slug"] or "").strip(),
        "shop_porch_enabled": bool(row["shop_porch_enabled"]),
        "shop_market_hold_enabled": bool(row["shop_market_hold_enabled"]),
        "shop_pickup_instructions": str(row["shop_pickup_instructions"] or "").strip(),
        "shop_market_label": market_label,
        "effective_market_label": _effective_market_label(market_label),
        "shop_access_mode": access_mode,
        "shop_access_pin": access_pin,
        "has_access_pin": bool(access_pin),
        "shop_max_open_holds": max_holds,
        "shop_hold_expiry_hours": expiry_hours,
        "venmo_handle": str(row["venmo_handle"] or "").strip(),
        "paypal_handle": str(row["paypal_handle"] or "").strip(),
    }


def _expire_stale_holds_in_tx(
    conn: sqlite3.Connection, merchant_id: int | None, now_iso: str
) -> int:
    """Cancel expired unpaid 'held' orders and release their stock inside an open transaction."""
    params: list[object] = [now_iso]
    m_clause = ""
    if merchant_id is not None:
        m_clause = " AND merchant_id = ?"
        params.append(int(merchant_id))
    stale_rows = conn.execute(
        f"""
        SELECT id, merchant_id
        FROM shop_orders
        WHERE status = 'held'
          AND payment_status = 'unpaid'
          AND COALESCE(expires_at, '') != ''
          AND expires_at <= ?{m_clause}
        """,
        params,
    ).fetchall()
    if not stale_rows:
        return 0
    for sr in stale_rows:
        oid = int(sr["id"])
        mid = int(sr["merchant_id"])
        ledger_rows = conn.execute(
            "SELECT stock_ledger_id FROM shop_order_items WHERE order_id = ? AND stock_ledger_id IS NOT NULL",
            (oid,),
        ).fetchall()
        for lr in ledger_rows:
            conn.execute(
                "DELETE FROM stock_ledger WHERE id = ? AND merchant_id = ? AND sale_item_id IS NULL",
                (int(lr["stock_ledger_id"]), mid),
            )
        conn.execute(
            "UPDATE shop_order_items SET stock_ledger_id = NULL WHERE order_id = ?",
            (oid,),
        )
        conn.execute(
            """
            UPDATE shop_orders
            SET status = 'cancelled', cancelled_at = ?, cancel_reason = 'expired'
            WHERE id = ? AND merchant_id = ?
            """,
            (now_iso, oid, mid),
        )
    return len(stale_rows)


def expire_stale_shop_holds(
    merchant_id: int | None = None, *, now_iso: str | None = None
) -> int:
    """Auto-cancel unpaid 'held' orders past expires_at and restore their held stock."""
    ts = str(now_iso or _now()).strip()
    conn = get_connection(isolation_level=None)
    in_tx = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        in_tx = True
        count = _expire_stale_holds_in_tx(conn, merchant_id, ts)
        conn.execute("COMMIT")
        in_tx = False
        return count
    except Exception:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def _generate_unique_slug(conn: sqlite3.Connection, merchant_id: int, base_name: str) -> str:
    base = slugify_shop_name(base_name)
    if base.startswith("demo-") and not is_demo_request():
        base = f"stand-{base}"[:60].strip("-")
    candidate = base
    suffix = 2
    while True:
        clash = conn.execute(
            "SELECT id FROM merchants WHERE LOWER(shop_slug) = LOWER(?) AND id != ?",
            (candidate, int(merchant_id)),
        ).fetchone()
        if not clash:
            return candidate
        tail = f"-{suffix}"
        candidate = f"{base[:60 - len(tail)].rstrip('-')}{tail}"
        suffix += 1


def _generate_order_code(conn: sqlite3.Connection, merchant_id: int) -> str:
    for _ in range(25):
        code = "FS-" + "".join(secrets.choice(_ORDER_CODE_ALPHABET) for _ in range(5))
        exists = conn.execute(
            "SELECT 1 FROM shop_orders WHERE merchant_id = ? AND order_code = ? LIMIT 1",
            (int(merchant_id), code),
        ).fetchone()
        if not exists:
            return code
    return "FS-" + secrets.token_hex(4).upper()


def _hydrate_orders(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict]:
    if not rows:
        return []
    orders = [dict(r) for r in rows]
    ids = [int(o["id"]) for o in orders]
    marks = ",".join("?" * len(ids))
    item_rows = conn.execute(
        f"""
        SELECT i.id, i.order_id, i.sku_id, i.name_snapshot, i.unit_label,
               i.quantity, i.unit_price_cents, i.subtotal_cents, i.stock_ledger_id,
               COALESCE(s.sell_mode, 'unit') AS sell_mode
        FROM shop_order_items i
        LEFT JOIN skus s ON s.id = i.sku_id
        WHERE i.order_id IN ({marks})
        ORDER BY i.id ASC
        """,
        ids,
    ).fetchall()
    by_order: dict[int, list[dict]] = {}
    for ir in item_rows:
        d = dict(ir)
        d["quantity"] = fmt_qty(d["quantity"])
        d["unit_price_cents"] = int(d["unit_price_cents"] or 0)
        d["subtotal_cents"] = int(d["subtotal_cents"] or 0)
        d["sell_mode"] = str(d.get("sell_mode") or "unit")
        d["priced_by_weight"] = d["sell_mode"] == "lb_stock_unit"
        by_order.setdefault(int(d["order_id"]), []).append(d)
    for o in orders:
        oid = int(o["id"])
        items = by_order.get(oid, [])
        o["items"] = items
        o["item_count"] = len(items)
        o["total_cents"] = int(o["total_cents"] or 0)
        o["total_dollars"] = round(o["total_cents"] / 100.0, 2)
        o["has_weight_items"] = any(it["priced_by_weight"] for it in items)
        o["all_weight_items"] = bool(items) and all(it["priced_by_weight"] for it in items)
    return orders


def get_shop_settings(merchant_id: int) -> dict:
    """Return Farm Stand storefront settings and payment handles for a merchant."""
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT id, name, shop_enabled, shop_slug, shop_porch_enabled,
                   shop_market_hold_enabled, shop_pickup_instructions,
                   shop_market_label, shop_access_mode, shop_access_pin,
                   shop_max_open_holds, shop_hold_expiry_hours,
                   venmo_handle, paypal_handle
            FROM merchants
            WHERE id = ?
            """,
            (int(merchant_id),),
        ).fetchone()
        if not row:
            return {
                "merchant_id": int(merchant_id),
                "merchant_name": "",
                "shop_enabled": False,
                "shop_slug": "",
                "shop_porch_enabled": True,
                "shop_market_hold_enabled": True,
                "shop_pickup_instructions": "",
                "shop_market_label": "",
                "effective_market_label": _DEFAULT_MARKET_LABEL,
                "shop_access_mode": "open",
                "shop_access_pin": "",
                "has_access_pin": False,
                "shop_max_open_holds": 3,
                "shop_hold_expiry_hours": 24,
                "venmo_handle": "",
                "paypal_handle": "",
            }
        return _settings_from_row(row)
    finally:
        conn.close()


def save_shop_settings(
    merchant_id: int,
    *,
    shop_enabled: bool,
    shop_slug: str = "",
    shop_porch_enabled: bool = True,
    shop_market_hold_enabled: bool = True,
    shop_pickup_instructions: str = "",
    shop_market_label: str = "",
    shop_access_mode: str = "open",
    shop_access_pin: str | None = None,
    shop_max_open_holds: int = 3,
    shop_hold_expiry_hours: int = 24,
) -> dict:
    """Validate and persist Farm Stand storefront configuration."""
    enabled = bool(shop_enabled)
    porch = bool(shop_porch_enabled)
    market = bool(shop_market_hold_enabled)
    instructions = str(shop_pickup_instructions or "").strip()[:600]
    market_label = str(shop_market_label or "").strip()[:120]

    clean_mode = str(shop_access_mode or "open").strip().lower()
    if clean_mode not in SHOP_ACCESS_MODES:
        raise ValueError("Invalid checkout access mode.")
    try:
        max_holds = int(shop_max_open_holds)
    except (TypeError, ValueError) as exc:
        raise ValueError("Max open holds must be a whole number between 1 and 20.") from exc
    if not (1 <= max_holds <= 20):
        raise ValueError("Max open holds must be between 1 and 20.")
    try:
        expiry_hours = int(shop_hold_expiry_hours)
    except (TypeError, ValueError) as exc:
        raise ValueError("Hold expiry hours must be a whole number between 0 and 336.") from exc
    if not (0 <= expiry_hours <= 336):
        raise ValueError("Hold expiry hours must be between 0 and 336.")

    if enabled and not (porch or market):
        raise ValueError("Enable at least one pickup option (Porch Pickup or Market Hold).")

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, name, shop_slug, shop_access_pin FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        if not row:
            raise ValueError("Merchant workspace not found.")

        existing_pin = str(row["shop_access_pin"] or "").strip()
        effective_pin = existing_pin if shop_access_pin is None else str(shop_access_pin).strip()
        if len(effective_pin) > 32:
            raise ValueError("Shared Farm Stand PIN must be 32 characters or fewer.")
        if clean_mode == "pin" and enabled and not (2 <= len(effective_pin) <= 32):
            raise ValueError("Shared Farm Stand PIN must be between 2 and 32 characters.")

        existing_slug = str(row["shop_slug"] or "").strip().lower()
        clean_slug = str(shop_slug or "").strip().lower()
        if not clean_slug:
            if existing_slug:
                clean_slug = existing_slug
            elif enabled:
                clean_slug = _generate_unique_slug(conn, int(merchant_id), str(row["name"] or ""))
        else:
            if not _SLUG_RE.fullmatch(clean_slug) or clean_slug.startswith("-") or clean_slug.endswith("-"):
                raise ValueError(
                    "Shop link may only use lowercase letters, numbers, and hyphens (no leading or trailing hyphen)."
                )
            if len(clean_slug) > 64:
                raise ValueError("Shop link must be 64 characters or fewer.")
            if clean_slug.startswith("demo-") and not is_demo_request() and clean_slug != existing_slug:
                raise ValueError("The 'demo-' prefix is reserved for the public demo.")
            dup = conn.execute(
                "SELECT id FROM merchants WHERE LOWER(shop_slug) = LOWER(?) AND id != ?",
                (clean_slug, int(merchant_id)),
            ).fetchone()
            if dup:
                raise ValueError(f"The shop link '{clean_slug}' is already taken. Try another slug.")

        try:
            conn.execute(
                """
                UPDATE merchants
                SET shop_enabled = ?,
                    shop_slug = ?,
                    shop_porch_enabled = ?,
                    shop_market_hold_enabled = ?,
                    shop_pickup_instructions = ?,
                    shop_market_label = ?,
                    shop_access_mode = ?,
                    shop_access_pin = ?,
                    shop_max_open_holds = ?,
                    shop_hold_expiry_hours = ?
                WHERE id = ?
                """,
                (
                    1 if enabled else 0,
                    clean_slug,
                    1 if porch else 0,
                    1 if market else 0,
                    instructions,
                    market_label,
                    clean_mode,
                    effective_pin,
                    max_holds,
                    expiry_hours,
                    int(merchant_id),
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"The shop link '{clean_slug}' is already taken. Try another slug.") from exc
    finally:
        conn.close()
    return get_shop_settings(merchant_id)


def get_public_shop_by_slug(slug: str) -> dict | None:
    """Return public storefront metadata and listed active non-fee SKUs for an enabled shop."""
    clean_slug = str(slug or "").strip().lower()
    if not clean_slug:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT id, name, shop_enabled, shop_slug, shop_porch_enabled,
                   shop_market_hold_enabled, shop_pickup_instructions,
                   shop_market_label, shop_access_mode, shop_access_pin,
                   shop_max_open_holds, shop_hold_expiry_hours,
                   venmo_handle, paypal_handle
            FROM merchants
            WHERE LOWER(shop_slug) = ? AND shop_enabled = 1
            """,
            (clean_slug,),
        ).fetchone()
        if not row:
            return None
        settings = _settings_from_row(row)
    finally:
        conn.close()

    # Release any expired unpaid holds before reading live stock.
    expire_stale_shop_holds(settings["merchant_id"])

    conn = get_connection()
    try:
        sku_rows = conn.execute(
            """
            SELECT s.id, s.name, s.variant_name, s.category, s.price_cents,
                   COALESCE(s.site_sort_order, 0) AS site_sort_order,
                   COALESCE(s.promo_kind, '') AS promo_kind,
                   COALESCE(s.promo_badge, '') AS promo_badge,
                   s.promo_price_cents,
                   COALESCE(s.sell_mode, 'unit') AS sell_mode,
                   COALESCE(s.photo_version, '') AS photo_version,
                   COALESCE(p.focal_x, 50) AS photo_focal_x,
                   COALESCE(p.focal_y, 50) AS photo_focal_y,
                   COALESCE(NULLIF(p.fit_mode, ''), 'cover') AS photo_fit_mode,
                   COALESCE(p.local_override, 1) AS photo_local_override,
                   COALESCE(SUM(l.delta), 0) AS on_hand
            FROM skus s
            LEFT JOIN stock_ledger l ON l.sku_id = s.id
            LEFT JOIN sku_photos p ON p.sku_id = s.id
            WHERE s.merchant_id = ?
              AND s.active = 1
              AND COALESCE(s.listed_on_shop, 0) = 1
              AND COALESCE(s.item_type, 'product') != 'fee'
            GROUP BY s.id
            ORDER BY CASE WHEN COALESCE(s.site_sort_order, 0) > 0 THEN 0 ELSE 1 END,
                     s.site_sort_order ASC,
                     s.category ASC,
                     s.name ASC,
                     s.variant_name ASC
            """,
            (settings["merchant_id"],),
        ).fetchall()
        site_row = conn.execute(
            """
            SELECT COALESCE(display_name, '') AS display_name,
                   COALESCE(theme_key, 'meadow') AS theme_key,
                   COALESCE(site_enabled, 0) AS site_enabled,
                   COALESCE(suspended_at, '') AS suspended_at
            FROM merchant_sites
            WHERE merchant_id = ?
            """,
            (settings["merchant_id"],),
        ).fetchone()
        logo_row = conn.execute(
            """
            SELECT id, version, focal_x, focal_y, fit_mode, alt_text
            FROM merchant_site_media
            WHERE merchant_id = ? AND slot = 'logo'
            ORDER BY sort_order ASC, id ASC
            LIMIT 1
            """,
            (settings["merchant_id"],),
        ).fetchone()
    finally:
        conn.close()

    raw_display_name = str(site_row["display_name"] or "").strip() if site_row else ""
    site_display_name = raw_display_name or settings["merchant_name"]
    raw_theme = str(site_row["theme_key"] or "meadow").strip().lower() if site_row else "meadow"
    site_theme = raw_theme if raw_theme in SHOP_SITE_THEMES else "meadow"
    site_enabled = bool(int(site_row["site_enabled"] or 0) == 1) if site_row else False
    suspended_at = str(site_row["suspended_at"] or "").strip() if site_row else ""
    site_published = bool(site_enabled and not suspended_at)
    site_logo = (
        {
            "id": int(logo_row["id"]),
            "version": str(logo_row["version"] or ""),
            "focal_x": clamp_focal(logo_row["focal_x"], default=50.0),
            "focal_y": clamp_focal(logo_row["focal_y"], default=50.0),
            "fit_mode": normalize_fit_mode(logo_row["fit_mode"], default="contain"),
            "alt_text": str(logo_row["alt_text"] or "").strip(),
        }
        if (logo_row and not suspended_at)
        else None
    )

    products: list[dict] = []
    categories: list[str] = []
    seen_cats: set[str] = set()
    for sr in sku_rows:
        sell_mode = str(sr["sell_mode"] or "unit")
        on_hand = fmt_qty(sr["on_hand"])
        max_qty = max(0, int(math.floor(float(on_hand))))
        price_cents = int(sr["price_cents"] or 0)
        name = str(sr["name"] or "").strip()
        variant = str(sr["variant_name"] or "").strip()
        category = str(sr["category"] or "").strip()
        if category and category not in seen_cats:
            seen_cats.add(category)
            categories.append(category)
        is_by_weight = sell_mode == "lb_stock_unit"
        promo = build_sku_promo_fields(
            price_cents,
            sr["promo_kind"],
            sr["promo_badge"],
            sr["promo_price_cents"],
        )
        products.append(
            {
                "id": int(sr["id"]),
                "name": name,
                "variant_name": variant,
                "label": name + (f" · {variant}" if variant else ""),
                "category": category,
                "price_cents": price_cents,
                "price_dollars": round(price_cents / 100.0, 2),
                "site_sort_order": int(sr["site_sort_order"] or 0),
                **promo,
                "sell_mode": sell_mode,
                "unit_label": "lb" if sell_mode in ("lb_stock_lb", "lb_stock_unit") else "each",
                "priced_by_weight": is_by_weight,
                "photo_version": str(sr["photo_version"] or ""),
                "photo_focal_x": clamp_focal(sr["photo_focal_x"], default=50.0),
                "photo_focal_y": clamp_focal(sr["photo_focal_y"], default=50.0),
                "photo_fit_mode": normalize_fit_mode(sr["photo_fit_mode"], default="cover"),
                "photo_local_override": (
                    int(sr["photo_local_override"])
                    if sr["photo_local_override"] is not None
                    else 1
                ),
                "on_hand": on_hand,
                "max_order_qty": max_qty,
                "in_stock": max_qty >= 1,
            }
        )

    categories.sort()
    has_hot_deals = any(p["promo_kind"] == "hot_deal" for p in products)
    has_featured = any(p["promo_kind"] == "featured" for p in products)

    # Never expose the shared PIN value to public shoppers.
    settings.pop("shop_access_pin", None)
    mode = settings["shop_access_mode"]
    return {
        **settings,
        "site_display_name": site_display_name,
        "site_theme": site_theme,
        "site_published": site_published,
        "site_logo": site_logo,
        "requires_pin": mode == "pin",
        "known_customers_only": mode == "known_customers",
        "products": products,
        "categories": categories,
        "has_hot_deals": has_hot_deals,
        "has_featured": has_featured,
    }


def create_public_shop_order_atomic(
    slug: str,
    *,
    customer_name: str,
    customer_phone: str = "",
    customer_email: str = "",
    fulfillment_type: str = "porch",
    pickup_note: str = "",
    payment_method: str = "venmo",
    items: list[dict],
    shop_manage_url: str = "",
    access_pin: str = "",
    client_ip: str = "",
) -> dict:
    """Atomically reserve stock and create a held Farm Stand pickup order."""
    clean_slug = str(slug or "").strip().lower()
    if not clean_slug:
        raise LookupError("Farm stand not found.")

    clean_customer = str(customer_name or "").strip()[:120]
    if not clean_customer:
        raise ValueError("Please enter your name.")

    clean_phone = str(customer_phone or "").strip()[:40]
    clean_email = str(customer_email or "").strip()[:120]
    clean_note = str(pickup_note or "").strip()[:300]
    clean_ip = str(client_ip or "").strip()[:64]

    phone_digits = normalize_phone_digits(clean_phone)
    email_valid = _is_valid_email(clean_email)
    if len(phone_digits) < 7 and not email_valid:
        raise ValueError("Please enter a valid phone number or email address to reserve your order.")

    clean_fulfillment = str(fulfillment_type or "porch").strip().lower()
    if clean_fulfillment not in ("porch", "market"):
        raise ValueError("Please select a valid pickup option.")

    clean_payment = str(payment_method or "venmo").strip().lower()
    if clean_payment not in SHOP_PAYMENT_METHODS:
        raise ValueError("Please choose Venmo, PayPal, or Cash at pickup.")

    if not items or not isinstance(items, list):
        raise ValueError("Please add at least one item to your order.")

    requested_by_sku: dict[int, float] = {}
    for entry in items:
        if not isinstance(entry, dict):
            raise ValueError("Invalid order item.")
        try:
            sku_id = int(entry.get("sku_id", 0))
            raw_qty = float(entry.get("quantity", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid item quantity.") from exc
        if sku_id <= 0 or raw_qty <= 0 or not math.isfinite(raw_qty):
            raise ValueError("Each item must have a positive quantity.")
        requested_by_sku[sku_id] = requested_by_sku.get(sku_id, 0.0) + raw_qty

    conn = get_connection(isolation_level=None)
    in_tx = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        in_tx = True

        m_row = conn.execute(
            """
            SELECT id, name, shop_enabled, shop_slug, shop_porch_enabled,
                   shop_market_hold_enabled, shop_pickup_instructions,
                   shop_market_label, shop_access_mode, shop_access_pin,
                   shop_max_open_holds, shop_hold_expiry_hours,
                   venmo_handle, paypal_handle
            FROM merchants
            WHERE LOWER(shop_slug) = ?
            """,
            (clean_slug,),
        ).fetchone()
        if not m_row or not int(m_row["shop_enabled"] or 0):
            raise LookupError("This farm stand is not accepting online orders right now.")

        merchant_id = int(m_row["id"])
        settings = _settings_from_row(m_row)
        now_dt = datetime.utcnow().replace(microsecond=0)
        now = now_dt.isoformat(timespec="seconds")

        # Release stale unpaid holds inside the same write lock before checking caps or stock.
        _expire_stale_holds_in_tx(conn, merchant_id, now)

        access_mode = settings["shop_access_mode"]
        if access_mode == "pin":
            provided_pin = str(access_pin or "").strip().lower()
            expected_pin = settings["shop_access_pin"].strip().lower()
            if not expected_pin or not hmac.compare_digest(provided_pin, expected_pin):
                raise ShopAccessDeniedError(
                    "Invalid Farm Stand PIN. Please check the PIN shared by the farm."
                )
        elif access_mode == "known_customers":
            if not is_known_workspace_customer(
                merchant_id, phone=clean_phone, email=clean_email
            ):
                raise ShopAccessDeniedError(
                    "Online reservations are restricted to existing farm customers matching a phone number or email on file."
                )

        max_holds = max(1, int(settings["shop_max_open_holds"] or 3))
        open_rows = conn.execute(
            """
            SELECT customer_phone, customer_email, client_ip
            FROM shop_orders
            WHERE merchant_id = ?
              AND status IN ('held', 'packed')
              AND payment_status = 'unpaid'
            """,
            (merchant_id,),
        ).fetchall()
        ip_holds = 0
        buyer_holds = 0
        email_low = clean_email.lower()
        for o_row in open_rows:
            if clean_ip and str(o_row["client_ip"] or "").strip() == clean_ip:
                ip_holds += 1
            same_phone = (
                len(phone_digits) >= 7
                and normalize_phone_digits(o_row["customer_phone"]) == phone_digits
            )
            same_email = (
                email_valid
                and str(o_row["customer_email"] or "").strip().lower() == email_low
            )
            if same_phone or same_email:
                buyer_holds += 1
        if ip_holds >= max_holds or buyer_holds >= max_holds:
            raise TooManyHoldsError(
                f"You already have {max_holds} open unpaid reservation(s). Please pick up or cancel an existing hold before placing another."
            )

        if clean_fulfillment == "porch":
            if not settings["shop_porch_enabled"]:
                raise ValueError("Porch pickup is currently unavailable for this farm stand.")
            fulfillment_label = "Porch Cooler Pickup"
        else:
            if not settings["shop_market_hold_enabled"]:
                raise ValueError("Market hold is currently unavailable for this farm stand.")
            fulfillment_label = settings["effective_market_label"]

        validated_items: list[dict] = []
        total_cents = 0

        for sku_id, raw_qty in requested_by_sku.items():
            sku_row = conn.execute(
                """
                SELECT id, name, variant_name, price_cents,
                       COALESCE(promo_kind, '') AS promo_kind,
                       promo_price_cents,
                       COALESCE(sell_mode, 'unit') AS sell_mode
                FROM skus
                WHERE id = ?
                  AND merchant_id = ?
                  AND active = 1
                  AND COALESCE(listed_on_shop, 0) = 1
                  AND COALESCE(item_type, 'product') != 'fee'
                """,
                (sku_id, merchant_id),
            ).fetchone()
            if not sku_row:
                raise ValueError("One of the requested items is no longer listed for sale.")

            sell_mode = str(sku_row["sell_mode"] or "unit")
            is_by_weight = sell_mode == "lb_stock_unit"
            name = str(sku_row["name"] or "").strip()
            variant = str(sku_row["variant_name"] or "").strip()
            label = name + (f" · {variant}" if variant else "")
            unit_label = "lb" if sell_mode in ("lb_stock_lb", "lb_stock_unit") else "each"

            if sell_mode == "lb_stock_lb":
                qty = fmt_qty(raw_qty)
                if float(qty) <= 0:
                    raise ValueError(f"Please enter a positive weight for {label}.")
            else:
                if abs(raw_qty - round(raw_qty)) > 1e-6:
                    raise ValueError(f"Please enter a whole-number quantity for {label}.")
                qty = int(round(raw_qty))
                if qty < 1:
                    raise ValueError(f"Please enter a positive quantity for {label}.")

            stock_row = conn.execute(
                "SELECT COALESCE(SUM(delta), 0) AS on_hand FROM stock_ledger WHERE sku_id = ?",
                (sku_id,),
            ).fetchone()
            on_hand = float(stock_row["on_hand"] or 0.0)
            needed = float(qty)
            if on_hand + 1e-6 < needed:
                avail = fmt_qty(max(0.0, on_hand))
                raise ValueError(f"Only {avail} left in stock for {label}.")

            promo = build_sku_promo_fields(
                int(sku_row["price_cents"] or 0),
                sku_row["promo_kind"],
                "",
                sku_row["promo_price_cents"],
            )
            unit_price_cents = int(promo["effective_price_cents"])
            subtotal_cents = 0 if is_by_weight else round(float(qty) * unit_price_cents)
            stock_delta = -qty
            total_cents += subtotal_cents
            validated_items.append(
                {
                    "sku_id": sku_id,
                    "name_snapshot": label,
                    "unit_label": unit_label,
                    "priced_by_weight": is_by_weight,
                    "quantity": qty,
                    "unit_price_cents": unit_price_cents,
                    "subtotal_cents": subtotal_cents,
                    "stock_delta": stock_delta,
                }
            )

        expiry_hours = int(settings["shop_hold_expiry_hours"])
        expires_at = (
            (now_dt + timedelta(hours=expiry_hours)).isoformat(timespec="seconds")
            if expiry_hours > 0
            else ""
        )
        order_code = _generate_order_code(conn, merchant_id)
        cur = conn.execute(
            """
            INSERT INTO shop_orders (
                merchant_id, order_code, status, fulfillment_type, fulfillment_label,
                customer_name, customer_phone, customer_email, pickup_note,
                payment_method, payment_status, total_cents,
                client_ip, expires_at, created_at
            ) VALUES (?, ?, 'held', ?, ?, ?, ?, ?, ?, ?, 'unpaid', ?, ?, ?, ?)
            """,
            (
                merchant_id,
                order_code,
                clean_fulfillment,
                fulfillment_label,
                clean_customer,
                clean_phone,
                clean_email,
                clean_note,
                clean_payment,
                total_cents,
                clean_ip,
                expires_at,
                now,
            ),
        )
        order_id = int(cur.lastrowid)
        hold_note = f"Farm Stand Hold #{order_code} ({clean_customer})"
        out_items: list[dict] = []
        for it in validated_items:
            l_cur = conn.execute(
                """
                INSERT INTO stock_ledger (
                    merchant_id, sku_id, delta, reason, sale_item_id, note, created_by, created_at
                ) VALUES (?, ?, ?, 'sale', NULL, ?, NULL, ?)
                """,
                (merchant_id, it["sku_id"], it["stock_delta"], hold_note, now),
            )
            ledger_id = int(l_cur.lastrowid)
            conn.execute(
                """
                INSERT INTO shop_order_items (
                    order_id, sku_id, name_snapshot, unit_label,
                    quantity, unit_price_cents, subtotal_cents, stock_ledger_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    it["sku_id"],
                    it["name_snapshot"],
                    it["unit_label"],
                    it["quantity"],
                    it["unit_price_cents"],
                    it["subtotal_cents"],
                    ledger_id,
                ),
            )
            out_items.append(
                {
                    "sku_id": it["sku_id"],
                    "name_snapshot": it["name_snapshot"],
                    "unit_label": it["unit_label"],
                    "priced_by_weight": bool(it["priced_by_weight"]),
                    "quantity": it["quantity"],
                    "unit_price_cents": it["unit_price_cents"],
                    "subtotal_cents": it["subtotal_cents"],
                }
            )

        conn.execute("COMMIT")
        in_tx = False
    except Exception:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()

    total_dollars = round(total_cents / 100.0, 2)
    has_weight_items = any(it["priced_by_weight"] for it in out_items)
    all_weight_items = bool(out_items) and all(it["priced_by_weight"] for it in out_items)
    if all_weight_items:
        ntfy_total = "TBD by weight"
    elif has_weight_items:
        ntfy_total = f"${total_dollars:.2f} + weight items"
    else:
        ntfy_total = f"${total_dollars:.2f}"
    try:
        item_summary = ", ".join(f"{it['quantity']}× {it['name_snapshot']}" for it in out_items[:4])
        if len(out_items) > 4:
            item_summary += f" (+{len(out_items) - 4} more)"
        notify_merchant_ntfy_async(
            merchant_id,
            f"New Farm Stand Hold #{order_code}",
            f"{clean_customer} · {ntfy_total} · {fulfillment_label}\n{item_summary}",
            click_url=shop_manage_url,
            tags="shopping_cart,package",
        )
    except Exception:
        pass

    return {
        "order_id": order_id,
        "order_code": order_code,
        "status": "held",
        "fulfillment_type": clean_fulfillment,
        "fulfillment_label": fulfillment_label,
        "pickup_instructions": settings["shop_pickup_instructions"],
        "customer_name": clean_customer,
        "payment_method": clean_payment,
        "total_cents": total_cents,
        "total_dollars": total_dollars,
        "has_weight_items": has_weight_items,
        "all_weight_items": all_weight_items,
        "venmo_handle": settings["venmo_handle"],
        "paypal_handle": settings["paypal_handle"],
        "merchant_name": settings["merchant_name"],
        "expires_at": expires_at,
        "hold_expiry_hours": expiry_hours,
        "items": out_items,
    }


def list_shop_orders(
    merchant_id: int, *, status_filter: str = "open", limit: int = 100
) -> list[dict]:
    """List Farm Stand orders for a merchant filtered by workflow status."""
    expire_stale_shop_holds(int(merchant_id))
    filt = str(status_filter or "open").strip().lower()
    params: list[object] = [int(merchant_id)]
    if filt == "all":
        where_status = ""
    elif filt == "held":
        where_status = " AND status = 'held'"
    elif filt == "packed":
        where_status = " AND status = 'packed'"
    elif filt == "completed":
        where_status = " AND status = 'completed'"
    elif filt == "cancelled":
        where_status = " AND status = 'cancelled'"
    else:
        where_status = " AND status IN ('held', 'packed')"
    params.append(max(1, min(500, int(limit))))

    conn = get_connection()
    try:
        rows = conn.execute(
            f"""
            SELECT id, merchant_id, order_code, status, fulfillment_type, fulfillment_label,
                   customer_name, customer_phone, customer_email, pickup_note,
                   payment_method, payment_status, total_cents, sale_id,
                   client_ip, expires_at, cancel_reason,
                   packed_at, completed_at, cancelled_at, created_at
            FROM shop_orders
            WHERE merchant_id = ?{where_status}
            ORDER BY id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        return _hydrate_orders(conn, rows)
    finally:
        conn.close()


def count_open_shop_orders(merchant_id: int) -> int:
    expire_stale_shop_holds(int(merchant_id))
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM shop_orders WHERE merchant_id = ? AND status IN ('held', 'packed')",
            (int(merchant_id),),
        ).fetchone()
        return int(row[0] or 0)
    finally:
        conn.close()


def _get_order_hydrated(conn: sqlite3.Connection, merchant_id: int, order_id: int) -> dict | None:
    row = conn.execute(
        """
        SELECT id, merchant_id, order_code, status, fulfillment_type, fulfillment_label,
               customer_name, customer_phone, customer_email, pickup_note,
               payment_method, payment_status, total_cents, sale_id,
               client_ip, expires_at, cancel_reason,
               packed_at, completed_at, cancelled_at, created_at
        FROM shop_orders
        WHERE id = ? AND merchant_id = ?
        """,
        (int(order_id), int(merchant_id)),
    ).fetchone()
    if not row:
        return None
    return _hydrate_orders(conn, [row])[0]


def mark_shop_order_packed(
    merchant_id: int, order_id: int, *, packed: bool = True
) -> dict:
    """Toggle an open Farm Stand order between 'held' and 'packed'."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, status FROM shop_orders WHERE id = ? AND merchant_id = ?",
            (int(order_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Order not found.")
        if row["status"] not in ("held", "packed"):
            raise ValueError("Only open orders can be marked packed or unpacked.")
        new_status = "packed" if packed else "held"
        packed_at = _now() if packed else ""
        conn.execute(
            "UPDATE shop_orders SET status = ?, packed_at = ? WHERE id = ? AND merchant_id = ?",
            (new_status, packed_at, int(order_id), int(merchant_id)),
        )
        conn.commit()
        order = _get_order_hydrated(conn, merchant_id, order_id)
        assert order is not None
        return order
    finally:
        conn.close()


def complete_shop_order(
    merchant_id: int,
    order_id: int,
    *,
    payment_method: str = "",
    actor_user_id: int | None = None,
) -> dict:
    """Convert a held/packed Farm Stand order into a completed sale without double-deducting stock."""
    conn = get_connection(isolation_level=None)
    in_tx = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        in_tx = True

        order = conn.execute(
            """
            SELECT id, merchant_id, order_code, status, customer_name,
                   payment_method, total_cents, sale_id
            FROM shop_orders
            WHERE id = ? AND merchant_id = ?
            """,
            (int(order_id), int(merchant_id)),
        ).fetchone()
        if not order:
            raise ValueError("Order not found.")
        if order["status"] == "cancelled":
            raise ValueError("Cancelled orders cannot be completed.")
        if order["status"] == "completed":
            raise ValueError("This order is already completed.")

        pm = (str(payment_method or "").strip().lower() or str(order["payment_method"] or "cash").strip().lower())
        if pm not in STAFF_PAYMENT_METHODS:
            raise ValueError(f"Unsupported payment method: {pm}")

        items = conn.execute(
            """
            SELECT id, sku_id, name_snapshot, quantity, unit_price_cents, stock_ledger_id
            FROM shop_order_items
            WHERE order_id = ?
            ORDER BY id ASC
            """,
            (int(order_id),),
        ).fetchall()

        now = _now()
        ext_id = f"shop-order-{int(order_id)}"
        existing_sale = conn.execute(
            "SELECT id FROM sales WHERE merchant_id = ? AND source = 'cash' AND external_id = ?",
            (int(merchant_id), ext_id),
        ).fetchone()
        if existing_sale:
            sale_id = int(existing_sale["id"])
        else:
            s_cur = conn.execute(
                """
                INSERT INTO sales (
                    merchant_id, source, external_id, occurred_at,
                    total_cents, cash_received_cents, payment_type,
                    status, created_by, created_at
                ) VALUES (?, 'cash', ?, ?, ?, NULL, ?, 'completed', ?, ?)
                """,
                (
                    int(merchant_id),
                    ext_id,
                    now,
                    int(order["total_cents"] or 0),
                    pm,
                    actor_user_id,
                    now,
                ),
            )
            sale_id = int(s_cur.lastrowid)
            final_note = f"Farm Stand Order #{order['order_code']} ({order['customer_name']})"
            for it in items:
                unit_cost_mills = snapshot_sku_unit_cost_mills(
                    conn, int(merchant_id), int(it["sku_id"])
                )
                si_cur = conn.execute(
                    """
                    INSERT INTO sale_items (
                        sale_id, sku_id, name_snapshot, quantity,
                        unit_price_cents, unit_cost_mills
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sale_id,
                        int(it["sku_id"]),
                        it["name_snapshot"],
                        fmt_qty(it["quantity"]),
                        int(it["unit_price_cents"] or 0),
                        unit_cost_mills,
                    ),
                )
                sale_item_id = int(si_cur.lastrowid)
                ledger_id = it["stock_ledger_id"]
                if ledger_id is not None:
                    conn.execute(
                        """
                        UPDATE stock_ledger
                        SET sale_item_id = ?, note = ?
                        WHERE id = ? AND sale_item_id IS NULL
                        """,
                        (sale_item_id, final_note, int(ledger_id)),
                    )

        conn.execute(
            """
            UPDATE shop_orders
            SET status = 'completed',
                payment_status = 'paid',
                payment_method = ?,
                sale_id = ?,
                completed_at = ?
            WHERE id = ? AND merchant_id = ?
            """,
            (pm, sale_id, now, int(order_id), int(merchant_id)),
        )
        conn.execute("COMMIT")
        in_tx = False
        result = _get_order_hydrated(conn, merchant_id, order_id)
        assert result is not None
        return result
    except Exception:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def cancel_shop_order(merchant_id: int, order_id: int) -> dict:
    """Cancel an open Farm Stand order and release its held stock immediately."""
    conn = get_connection(isolation_level=None)
    in_tx = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        in_tx = True

        order = conn.execute(
            "SELECT id, status FROM shop_orders WHERE id = ? AND merchant_id = ?",
            (int(order_id), int(merchant_id)),
        ).fetchone()
        if not order:
            raise ValueError("Order not found.")
        if order["status"] == "completed":
            raise ValueError(
                "Completed orders cannot be cancelled here — void the sale on the Sales page instead."
            )
        if order["status"] == "cancelled":
            conn.execute("COMMIT")
            in_tx = False
            result = _get_order_hydrated(conn, merchant_id, order_id)
            assert result is not None
            return result

        ledger_rows = conn.execute(
            "SELECT stock_ledger_id FROM shop_order_items WHERE order_id = ? AND stock_ledger_id IS NOT NULL",
            (int(order_id),),
        ).fetchall()
        for lr in ledger_rows:
            conn.execute(
                "DELETE FROM stock_ledger WHERE id = ? AND merchant_id = ? AND sale_item_id IS NULL",
                (int(lr["stock_ledger_id"]), int(merchant_id)),
            )

        conn.execute(
            "UPDATE shop_order_items SET stock_ledger_id = NULL WHERE order_id = ?",
            (int(order_id),),
        )
        conn.execute(
            "UPDATE shop_orders SET status = 'cancelled', cancelled_at = ?, cancel_reason = 'manual' WHERE id = ? AND merchant_id = ?",
            (_now(), int(order_id), int(merchant_id)),
        )
        conn.execute("COMMIT")
        in_tx = False
        result = _get_order_hydrated(conn, merchant_id, order_id)
        assert result is not None
        return result
    except Exception:
        if in_tx:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()
