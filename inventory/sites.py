"""Merchant public farm websites (/f/{slug}), media, marketplace schedule, and contact inquiries."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlsplit

from inventory.db import get_connection
from inventory.shop import _SLUG_RE, _generate_unique_slug, _is_valid_email
from inventory.stock import fmt_qty
from shared.bridge import (
    list_public_homestead_drops_for_merchant,
    notify_merchant_ntfy_async,
)
from shared.db import is_demo_request
from shared.media import (
    MERCHANT_MEDIA_QUOTA_BYTES,
    check_merchant_media_quota,
    clamp_focal,
    get_merchant_media_usage_bytes,
    normalize_fit_mode,
    process_uploaded_image,
)
from shared.merchants import resolve_merchant_tz
from shared.runtime_mode import get_runtime_mode
from shared.tz import local_today

SITE_THEMES: dict[str, str] = {
    "meadow": "Meadow Green",
    "barnwood": "Barnwood Warm",
    "slate": "Slate & Cream",
    "harvest": "Harvest Amber",
}
SITE_HERO_STYLES: dict[str, str] = {
    "banner": "Full-bleed banner (text over image)",
    "above": "Wide banner above intro",
    "split": "Split side-by-side",
}
DEFAULT_SECTION_ORDER: tuple[str, ...] = (
    "about",
    "products",
    "seasonal_drops",
    "gallery",
    "markets",
    "faq",
    "drops",
    "contact",
)
SECTION_META: dict[str, dict[str, str]] = {
    "about": {"label": "About / Our Story", "anchor": "about", "nav_label": "About"},
    "products": {
        "label": "Available Now (Sale Items)",
        "anchor": "products",
        "nav_label": "Products",
    },
    "seasonal_drops": {
        "label": "Seasonal Pre-Orders & Picking Drops",
        "anchor": "seasonal-drops",
        "nav_label": "Seasonal Drops",
    },
    "gallery": {"label": "Photo Gallery", "anchor": "gallery", "nav_label": "Gallery"},
    "markets": {
        "label": "Where to Find Us & Markets",
        "anchor": "markets",
        "nav_label": "Markets",
    },
    "faq": {"label": "FAQ", "anchor": "faq", "nav_label": "FAQ"},
    "drops": {
        "label": "Drop-Alert Mailing List",
        "anchor": "drops",
        "nav_label": "Drop Alerts",
    },
    "contact": {"label": "Contact Us", "anchor": "contact", "nav_label": "Contact"},
}
PROMO_KINDS: tuple[str, ...] = ("", "featured", "hot_deal")
MAX_PROMO_BADGE_LEN = 32
SITE_MEDIA_SLOTS = ("logo", "hero", "gallery")
MAX_GALLERY_MEDIA = 6
MAX_HIGHLIGHTS = 12
MAX_FAQ_ITEMS = 12
INQUIRY_STATUSES = ("new", "read", "replied", "archived")
CONTACT_RATE_LIMIT = 5
CONTACT_RATE_WINDOW_SECONDS = 600
MIN_PREVIEW_LIMIT = 1
MAX_PREVIEW_LIMIT = 12
DEFAULT_PREVIEW_LIMIT = 12
SUBSCRIBE_RATE_LIMIT = 5
SUBSCRIBE_RATE_WINDOW_SECONDS = 600
STAT_FIELDS = frozenset({"site_views", "shop_clicks", "contact_submits", "drop_signups"})

_STAT_UPSERT_SQL: dict[str, str] = {
    field: (
        f"INSERT INTO merchant_site_daily_stats (merchant_id, stat_date, {field}) "
        f"VALUES (?, ?, 1) "
        f"ON CONFLICT(merchant_id, stat_date) DO UPDATE SET {field} = {field} + 1"
    )
    for field in STAT_FIELDS
}

_BOT_UA_TOKENS: tuple[str, ...] = (
    "bot",
    "spider",
    "crawl",
    "slurp",
    "facebookexternalhit",
    "twitterbot",
    "linkedinbot",
    "slackbot",
    "whatsapp",
    "applebot",
    "headless",
    "uptime",
    "kuma",
    "pingdom",
    "curl/",
    "wget/",
)

_SUBSCRIBE_RL_LOCK = threading.Lock()
_SUBSCRIBE_RL_BUCKETS: dict[str, list[float]] = {}

logger = logging.getLogger(__name__)


def is_bot_user_agent(ua: str | None) -> bool:
    """Return True for blank or known crawler/monitor User-Agent headers."""
    cleaned = str(ua or "").strip().lower()
    if not cleaned:
        return True
    return any(token in cleaned for token in _BOT_UA_TOKENS)


def _merchant_today_date(merchant_id: int) -> date:
    """Return today's local calendar date for merchant_id, falling back to UTC."""
    try:
        tz = resolve_merchant_tz(int(merchant_id))
        return local_today(tz)
    except Exception:
        return datetime.now(timezone.utc).date()


def record_site_stat(
    merchant_id: int, field: str, *, stat_date: str | None = None
) -> bool:
    """Atomically increment a privacy-friendly daily counter for a merchant site."""
    clean_field = str(field or "").strip()
    if clean_field not in STAT_FIELDS:
        raise ValueError(f"Unsupported site stat field: {field}")
    if get_runtime_mode() != "primary":
        return False
    try:
        mid = int(merchant_id)
    except (TypeError, ValueError):
        return False
    if mid <= 0:
        return False

    if stat_date is not None and str(stat_date).strip():
        raw_date = str(stat_date).strip()[:10]
        try:
            day_str = date.fromisoformat(raw_date).isoformat()
        except ValueError:
            day_str = _merchant_today_date(mid).isoformat()
    else:
        day_str = _merchant_today_date(mid).isoformat()

    conn = None
    try:
        conn = get_connection()
        conn.execute(_STAT_UPSERT_SQL[clean_field], (mid, day_str))
        conn.commit()
        return True
    except sqlite3.Error:
        logger.warning(
            "Failed to record site stat %s for merchant %s",
            clean_field,
            mid,
            exc_info=True,
        )
        return False
    finally:
        if conn is not None:
            conn.close()


def get_site_daily_stats_summary(merchant_id: int, days: int = 30) -> dict:
    """Return rolling daily site activity totals and per-day breakdown (newest first)."""
    try:
        clamped_days = max(1, min(90, int(days)))
    except (TypeError, ValueError):
        clamped_days = 30

    mid = int(merchant_id)
    today = _merchant_today_date(mid)
    start_date = (today - timedelta(days=clamped_days - 1)).isoformat()

    totals = {
        "site_views": 0,
        "shop_clicks": 0,
        "contact_submits": 0,
        "drop_signups": 0,
    }
    daily: list[dict] = []

    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT stat_date, site_views, shop_clicks, contact_submits, drop_signups
            FROM merchant_site_daily_stats
            WHERE merchant_id = ? AND stat_date >= ?
            ORDER BY stat_date DESC
            """,
            (mid, start_date),
        ).fetchall()
    finally:
        conn.close()

    for r in rows:
        sv = int(r["site_views"] or 0)
        sc = int(r["shop_clicks"] or 0)
        cs = int(r["contact_submits"] or 0)
        ds = int(r["drop_signups"] or 0)
        totals["site_views"] += sv
        totals["shop_clicks"] += sc
        totals["contact_submits"] += cs
        totals["drop_signups"] += ds
        daily.append(
            {
                "stat_date": str(r["stat_date"] or ""),
                "site_views": sv,
                "shop_clicks": sc,
                "contact_submits": cs,
                "drop_signups": ds,
            }
        )

    return {
        "days": clamped_days,
        "totals": totals,
        "daily": daily,
    }


class InquiryRateLimitError(ValueError):
    """Raised when a client IP exceeds the contact form rate limit."""


class SubscriberRateLimitError(ValueError):
    """Raised when a client IP exceeds the drop-alert signup rate limit."""


def reset_subscribe_rate_limits() -> None:
    """Clear in-memory drop-alert signup rate-limit buckets (used in tests)."""
    with _SUBSCRIBE_RL_LOCK:
        _SUBSCRIBE_RL_BUCKETS.clear()


def _clamp_preview_limit(raw: object, default: int = DEFAULT_PREVIEW_LIMIT) -> int:
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(MIN_PREVIEW_LIMIT, min(MAX_PREVIEW_LIMIT, val))


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


_now_iso = _now


def _validate_http_url(raw: str | None, field_label: str) -> str:
    """Allow blank values or strict http:// / https:// URLs only."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) > 500:
        raise ValueError(f"{field_label} must be 500 characters or fewer.")
    if any(ord(ch) < 32 for ch in cleaned) or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"{field_label} must be a valid http:// or https:// URL.")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{field_label} must start with http:// or https://.")
    return cleaned


def _parse_highlights(raw_text: str | None) -> list[str]:
    """Split comma/newline separated highlights into up to 12 clean entries."""
    items: list[str] = []
    for part in re.split(r"[\r\n,]+", str(raw_text or "")):
        txt = part.strip()[:80]
        if txt:
            items.append(txt)
        if len(items) >= MAX_HIGHLIGHTS:
            break
    return items


def _parse_faq_pairs(questions: list[str], answers: list[str]) -> list[dict[str, str]]:
    """Pair faq_q / faq_a inputs, keeping up to 12 non-empty Q&A items."""
    out: list[dict[str, str]] = []
    for raw_q, raw_a in zip(questions, answers):
        q = str(raw_q or "").strip()[:200]
        a = str(raw_a or "").strip()[:1000]
        if q and a:
            out.append({"q": q, "a": a})
        if len(out) >= MAX_FAQ_ITEMS:
            break
    return out


def _safe_json_list(raw: str | None) -> list:
    try:
        parsed = json.loads(str(raw or "[]"))
        return parsed if isinstance(parsed, list) else []
    except (TypeError, ValueError):
        return []


def _split_paragraphs(body: str) -> list[str]:
    txt = str(body or "").strip()
    if not txt:
        return []
    return [p.strip() for p in re.split(r"(?:\r?\n\s*){2,}", txt) if p.strip()]


def normalize_section_order(raw: object) -> list[str]:
    """Normalize a section order list or JSON string against DEFAULT_SECTION_ORDER."""
    items: list = []
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned:
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, list):
                    items = parsed
            except (TypeError, ValueError):
                items = []
    elif isinstance(raw, (list, tuple)):
        items = list(raw)

    valid_set = set(DEFAULT_SECTION_ORDER)
    ordered: list[str] = []
    seen: set[str] = set()
    for entry in items:
        key = str(entry or "").strip().lower()
        if key in valid_set and key not in seen:
            seen.add(key)
            ordered.append(key)
    for key in DEFAULT_SECTION_ORDER:
        if key not in seen:
            ordered.append(key)
    return ordered


def build_sku_promo_fields(
    price_cents: int,
    promo_kind: str | None,
    promo_badge: str | None,
    promo_price_cents: int | None,
) -> dict:
    """Compute normalized promotion badge, effective deal price, and discount percentage."""
    base_cents = int(price_cents or 0)
    clean_kind = str(promo_kind or "").strip().lower()
    if clean_kind not in PROMO_KINDS:
        clean_kind = ""

    if clean_kind == "":
        clean_badge = ""
        raw_promo_cents: int | None = None
    else:
        clean_badge = str(promo_badge or "").strip()[:MAX_PROMO_BADGE_LEN]
        raw_promo_cents = None
        if promo_price_cents is not None and str(promo_price_cents).strip() != "":
            try:
                raw_promo_cents = int(promo_price_cents)
            except (TypeError, ValueError):
                raw_promo_cents = None

    has_valid_deal = (
        clean_kind in ("featured", "hot_deal")
        and raw_promo_cents is not None
        and 0 <= raw_promo_cents < base_cents
    )
    effective_cents = raw_promo_cents if has_valid_deal else base_cents
    stored_promo_cents = raw_promo_cents if has_valid_deal else None
    has_deal_price = effective_cents < base_cents
    discount_pct = (
        int(round((base_cents - effective_cents) * 100 / base_cents))
        if (has_deal_price and base_cents > 0)
        else 0
    )

    if clean_kind == "":
        badge_display = ""
    elif clean_badge:
        badge_display = clean_badge
    elif clean_kind == "hot_deal":
        badge_display = "Hot Deal"
    else:
        badge_display = "Featured"

    return {
        "promo_kind": clean_kind,
        "promo_badge": clean_badge,
        "promo_badge_display": badge_display,
        "promo_price_cents": stored_promo_cents,
        "promo_price_dollars": (
            round(stored_promo_cents / 100.0, 2)
            if stored_promo_cents is not None
            else None
        ),
        "effective_price_cents": effective_cents,
        "effective_price_dollars": round(effective_cents / 100.0, 2),
        "has_deal_price": has_deal_price,
        "discount_pct": discount_pct,
    }


def _bump_site_updated_at(conn: sqlite3.Connection, merchant_id: int, now_iso: str) -> None:
    conn.execute(
        "UPDATE merchant_sites SET updated_at = ? WHERE merchant_id = ?",
        (now_iso, int(merchant_id)),
    )


def _site_select_sql(where_clause: str) -> str:
    return f"""
        SELECT
            m.id AS merchant_id,
            m.name AS merchant_name,
            COALESCE(m.shop_slug, '') AS shop_slug,
            COALESCE(m.shop_enabled, 0) AS shop_enabled,
            COALESCE(s.site_enabled, 0) AS site_enabled,
            COALESCE(NULLIF(s.theme_key, ''), 'meadow') AS theme_key,
            COALESCE(NULLIF(s.hero_style, ''), 'banner') AS hero_style,
            COALESCE(s.display_name, '') AS display_name,
            COALESCE(s.tagline, '') AS tagline,
            COALESCE(NULLIF(s.about_title, ''), 'About Our Farm') AS about_title,
            COALESCE(s.about_body, '') AS about_body,
            COALESCE(s.highlights_json, '[]') AS highlights_json,
            COALESCE(s.announcement_text, '') AS announcement_text,
            COALESCE(s.announcement_url, '') AS announcement_url,
            COALESCE(s.show_shop_preview, 1) AS show_shop_preview,
            COALESCE(s.show_markets, 1) AS show_markets,
            COALESCE(s.farm_address, '') AS farm_address,
            COALESCE(s.farm_hours, '') AS farm_hours,
            COALESCE(s.maps_url, '') AS maps_url,
            COALESCE(s.contact_email, '') AS contact_email,
            COALESCE(s.contact_phone, '') AS contact_phone,
            COALESCE(s.contact_form_enabled, 1) AS contact_form_enabled,
            COALESCE(s.social_instagram, '') AS social_instagram,
            COALESCE(s.social_facebook, '') AS social_facebook,
            COALESCE(s.faq_json, '[]') AS faq_json,
            COALESCE(s.preview_limit, 12) AS preview_limit,
            COALESCE(s.show_homestead_drops, 1) AS show_homestead_drops,
            COALESCE(s.section_order_json, '') AS section_order_json,
            COALESCE(s.suspended_at, '') AS suspended_at,
            COALESCE(s.suspended_reason, '') AS suspended_reason,
            COALESCE(s.updated_at, '') AS updated_at
        FROM merchants m
        LEFT JOIN merchant_sites s ON s.merchant_id = m.id
        {where_clause}
    """


def _build_site_dict(row: sqlite3.Row | dict, *, public_view: bool = False) -> dict:
    raw_theme = str(row["theme_key"] or "meadow").strip().lower()
    theme_key = raw_theme if raw_theme in SITE_THEMES else "meadow"
    raw_hero_style = str(row["hero_style"] or "banner").strip().lower()
    hero_style = raw_hero_style if raw_hero_style in SITE_HERO_STYLES else "banner"
    merchant_name = str(row["merchant_name"] or "").strip()
    raw_display_name = str(row["display_name"] or "").strip()
    display_name = (raw_display_name or merchant_name) if public_view else raw_display_name
    about_body = str(row["about_body"] or "").strip()

    highlights = [
        str(item).strip()
        for item in _safe_json_list(row["highlights_json"])
        if str(item).strip()
    ][:MAX_HIGHLIGHTS]

    faq: list[dict[str, str]] = []
    for entry in _safe_json_list(row["faq_json"]):
        if isinstance(entry, dict):
            q = str(entry.get("q") or "").strip()
            a = str(entry.get("a") or "").strip()
            if q and a:
                faq.append({"q": q, "a": a})
        if len(faq) >= MAX_FAQ_ITEMS:
            break

    return {
        "merchant_id": int(row["merchant_id"]),
        "merchant_name": merchant_name,
        "shop_slug": str(row["shop_slug"] or "").strip(),
        "shop_enabled": bool(int(row["shop_enabled"] or 0)),
        "site_enabled": bool(int(row["site_enabled"] or 0)),
        "theme_key": theme_key,
        "hero_style": hero_style,
        "display_name": display_name,
        "effective_name": raw_display_name or merchant_name,
        "tagline": str(row["tagline"] or "").strip(),
        "about_title": str(row["about_title"] or "About Our Farm").strip() or "About Our Farm",
        "about_body": about_body,
        "about_paragraphs": _split_paragraphs(about_body),
        "highlights": highlights,
        "highlights_text": "\n".join(highlights),
        "announcement_text": str(row["announcement_text"] or "").strip(),
        "announcement_url": str(row["announcement_url"] or "").strip(),
        "show_shop_preview": bool(int(row["show_shop_preview"])),
        "show_markets": bool(int(row["show_markets"])),
        "farm_address": str(row["farm_address"] or "").strip(),
        "farm_hours": str(row["farm_hours"] or "").strip(),
        "maps_url": str(row["maps_url"] or "").strip(),
        "contact_email": str(row["contact_email"] or "").strip(),
        "contact_phone": str(row["contact_phone"] or "").strip(),
        "contact_form_enabled": bool(int(row["contact_form_enabled"])),
        "social_instagram": str(row["social_instagram"] or "").strip(),
        "social_facebook": str(row["social_facebook"] or "").strip(),
        "faq": faq,
        "preview_limit": _clamp_preview_limit(
            row["preview_limit"], default=DEFAULT_PREVIEW_LIMIT
        ),
        "show_homestead_drops": bool(
            int(row["show_homestead_drops"] if row["show_homestead_drops"] is not None else 1)
        ),
        "section_order": normalize_section_order(
            row["section_order_json"] if "section_order_json" in row.keys() else ""
        ),
        "suspended_at": str(row["suspended_at"] or "").strip(),
        "suspended_reason": str(row["suspended_reason"] or "").strip(),
        "updated_at": str(row["updated_at"] or "").strip(),
    }


def _default_fit_mode_for_slot(slot: str) -> str:
    return "contain" if str(slot or "").strip().lower() == "logo" else "cover"


def _media_meta_from_row(row: sqlite3.Row | dict) -> dict:
    mid = int(row["id"])
    slot = str(row["slot"] or "")
    version = str(row["version"] or "")
    default_fit = _default_fit_mode_for_slot(slot)
    keys = set(row.keys())
    return {
        "id": mid,
        "merchant_id": int(row["merchant_id"]),
        "slot": slot,
        "caption": str(row["caption"] or "").strip(),
        "alt_text": str((row["alt_text"] if "alt_text" in keys else "") or "").strip(),
        "focal_x": clamp_focal(row["focal_x"] if "focal_x" in keys else 50.0, default=50.0),
        "focal_y": clamp_focal(row["focal_y"] if "focal_y" in keys else 50.0, default=50.0),
        "fit_mode": normalize_fit_mode(
            row["fit_mode"] if "fit_mode" in keys else default_fit,
            default=default_fit,
        ),
        "byte_size": int((row["byte_size"] if "byte_size" in keys else 0) or 0),
        "sort_order": int(row["sort_order"] or 0),
        "content_type": str(row["content_type"] or ""),
        "version": version,
        "updated_at": str(row["updated_at"] or ""),
        "url": f"/site-media/{mid}?v={version}",
    }


def get_site_settings(merchant_id: int) -> dict:
    """Return farm website settings joined with shared merchant slug and shop state."""
    conn = get_connection()
    try:
        row = conn.execute(
            _site_select_sql("WHERE m.id = ?"),
            (int(merchant_id),),
        ).fetchone()
        if not row:
            raise ValueError("Merchant workspace not found.")
        return _build_site_dict(row, public_view=False)
    finally:
        conn.close()


def suspend_merchant_site(merchant_id: int, reason: str = "") -> dict:
    """Suspend a merchant's public farm website with an optional reason."""
    clean_reason = str(reason or "").strip()[:300]
    now = _now_iso()
    conn = get_connection()
    try:
        m_row = conn.execute(
            "SELECT id FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        if not m_row:
            raise ValueError("Merchant workspace not found.")
        conn.execute(
            """
            INSERT INTO merchant_sites (
                merchant_id, suspended_at, suspended_reason, updated_at
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(merchant_id) DO UPDATE SET
                suspended_at = excluded.suspended_at,
                suspended_reason = excluded.suspended_reason,
                updated_at = excluded.updated_at
            """,
            (int(merchant_id), now, clean_reason, now),
        )
        conn.commit()
    finally:
        conn.close()
    return get_site_settings(merchant_id)


def unsuspend_merchant_site(merchant_id: int) -> dict:
    """Clear suspension fields on a merchant's farm website."""
    now = _now_iso()
    conn = get_connection()
    try:
        m_row = conn.execute(
            "SELECT id FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        if not m_row:
            raise ValueError("Merchant workspace not found.")
        conn.execute(
            """
            UPDATE merchant_sites
            SET suspended_at = '', suspended_reason = '', updated_at = ?
            WHERE merchant_id = ?
            """,
            (now, int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()
    return get_site_settings(merchant_id)


def list_merchant_sites_for_admin() -> dict[int, dict]:
    """Return site publication and moderation status keyed by merchant_id for Super Admin."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT
                m.id AS merchant_id,
                COALESCE(m.shop_slug, '') AS shop_slug,
                COALESCE(s.site_enabled, 0) AS site_enabled,
                COALESCE(s.display_name, '') AS display_name,
                COALESCE(s.suspended_at, '') AS suspended_at,
                COALESCE(s.suspended_reason, '') AS suspended_reason,
                COALESCE(s.updated_at, '') AS updated_at
            FROM merchants m
            LEFT JOIN merchant_sites s ON s.merchant_id = m.id
            ORDER BY m.id ASC
            """
        ).fetchall()
        out: dict[int, dict] = {}
        for r in rows:
            mid = int(r["merchant_id"])
            out[mid] = {
                "merchant_id": mid,
                "shop_slug": str(r["shop_slug"] or "").strip(),
                "site_enabled": bool(int(r["site_enabled"] or 0)),
                "display_name": str(r["display_name"] or "").strip(),
                "suspended_at": str(r["suspended_at"] or "").strip(),
                "suspended_reason": str(r["suspended_reason"] or "").strip(),
                "updated_at": str(r["updated_at"] or "").strip(),
            }
        return out
    finally:
        conn.close()


def save_site_settings(
    merchant_id: int,
    *,
    site_enabled: bool,
    shop_slug: str = "",
    theme_key: str = "meadow",
    hero_style: str = "banner",
    display_name: str = "",
    tagline: str = "",
    about_title: str = "About Our Farm",
    about_body: str = "",
    highlights_text: str = "",
    announcement_text: str = "",
    announcement_url: str = "",
    show_shop_preview: bool = True,
    show_markets: bool = True,
    show_homestead_drops: bool | int = True,
    farm_address: str = "",
    farm_hours: str = "",
    maps_url: str = "",
    contact_email: str = "",
    contact_phone: str = "",
    contact_form_enabled: bool = True,
    social_instagram: str = "",
    social_facebook: str = "",
    faq_questions: list[str] | None = None,
    faq_answers: list[str] | None = None,
    preview_limit: object = DEFAULT_PREVIEW_LIMIT,
) -> dict:
    """Validate and save merchant_sites settings alongside shared merchants.shop_slug."""
    enabled = bool(site_enabled)
    clean_theme = str(theme_key or "meadow").strip().lower()
    if clean_theme not in SITE_THEMES:
        raise ValueError("Please choose a valid website theme.")
    clean_hero_style = str(hero_style or "banner").strip().lower()
    if clean_hero_style not in SITE_HERO_STYLES:
        raise ValueError("Please choose a valid hero layout.")

    clean_display_name = str(display_name or "").strip()[:120]
    clean_tagline = str(tagline or "").strip()[:240]
    clean_about_title = str(about_title or "").strip()[:120] or "About Our Farm"
    clean_about_body = str(about_body or "").strip()[:8000]
    clean_announcement_text = str(announcement_text or "").strip()[:280]
    clean_announcement_url = _validate_http_url(announcement_url, "Announcement URL")
    clean_farm_address = str(farm_address or "").strip()[:300]
    clean_farm_hours = str(farm_hours or "").strip()[:300]
    clean_maps_url = _validate_http_url(maps_url, "Maps URL")
    clean_contact_email = str(contact_email or "").strip()[:120]
    if clean_contact_email and not _is_valid_email(clean_contact_email):
        raise ValueError("Please enter a valid contact email address.")
    clean_contact_phone = str(contact_phone or "").strip()[:40]
    clean_instagram = _validate_http_url(social_instagram, "Instagram URL")
    clean_facebook = _validate_http_url(social_facebook, "Facebook URL")

    highlights = _parse_highlights(highlights_text)
    faq = _parse_faq_pairs(faq_questions or [], faq_answers or [])
    clean_preview_limit = _clamp_preview_limit(preview_limit, default=DEFAULT_PREVIEW_LIMIT)
    if isinstance(show_homestead_drops, str):
        clean_show_homestead_drops = show_homestead_drops.strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
    else:
        clean_show_homestead_drops = bool(show_homestead_drops)
    now = _now()

    conn = get_connection()
    try:
        m_row = conn.execute(
            "SELECT id, name, shop_slug FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        if not m_row:
            raise ValueError("Merchant workspace not found.")

        existing_slug = str(m_row["shop_slug"] or "").strip().lower()
        clean_slug = str(shop_slug or "").strip().lower()
        if not clean_slug:
            if existing_slug:
                clean_slug = existing_slug
            elif enabled:
                clean_slug = _generate_unique_slug(conn, int(merchant_id), str(m_row["name"] or ""))
        else:
            if not _SLUG_RE.fullmatch(clean_slug) or clean_slug.startswith("-") or clean_slug.endswith("-"):
                raise ValueError(
                    "Farm link may only use lowercase letters, numbers, and hyphens (no leading or trailing hyphen)."
                )
            if len(clean_slug) > 64:
                raise ValueError("Farm link must be 64 characters or fewer.")
            if clean_slug.startswith("demo-") and not is_demo_request() and clean_slug != existing_slug:
                raise ValueError("The 'demo-' prefix is reserved for the public demo.")
            dup = conn.execute(
                "SELECT id FROM merchants WHERE LOWER(shop_slug) = LOWER(?) AND id != ?",
                (clean_slug, int(merchant_id)),
            ).fetchone()
            if dup:
                raise ValueError(f"The link '{clean_slug}' is already taken. Try another slug.")

        try:
            conn.execute(
                "UPDATE merchants SET shop_slug = ? WHERE id = ?",
                (clean_slug, int(merchant_id)),
            )
            conn.execute(
                """
                INSERT INTO merchant_sites (
                    merchant_id, site_enabled, theme_key, hero_style, display_name, tagline,
                    about_title, about_body, highlights_json, announcement_text, announcement_url,
                    show_shop_preview, show_markets, show_homestead_drops, farm_address, farm_hours, maps_url,
                    contact_email, contact_phone, contact_form_enabled,
                    social_instagram, social_facebook, faq_json, preview_limit, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(merchant_id) DO UPDATE SET
                    site_enabled = excluded.site_enabled,
                    theme_key = excluded.theme_key,
                    hero_style = excluded.hero_style,
                    display_name = excluded.display_name,
                    tagline = excluded.tagline,
                    about_title = excluded.about_title,
                    about_body = excluded.about_body,
                    highlights_json = excluded.highlights_json,
                    announcement_text = excluded.announcement_text,
                    announcement_url = excluded.announcement_url,
                    show_shop_preview = excluded.show_shop_preview,
                    show_markets = excluded.show_markets,
                    show_homestead_drops = excluded.show_homestead_drops,
                    farm_address = excluded.farm_address,
                    farm_hours = excluded.farm_hours,
                    maps_url = excluded.maps_url,
                    contact_email = excluded.contact_email,
                    contact_phone = excluded.contact_phone,
                    contact_form_enabled = excluded.contact_form_enabled,
                    social_instagram = excluded.social_instagram,
                    social_facebook = excluded.social_facebook,
                    faq_json = excluded.faq_json,
                    preview_limit = excluded.preview_limit,
                    updated_at = excluded.updated_at
                """,
                (
                    int(merchant_id),
                    1 if enabled else 0,
                    clean_theme,
                    clean_hero_style,
                    clean_display_name,
                    clean_tagline,
                    clean_about_title,
                    clean_about_body,
                    json.dumps(highlights),
                    clean_announcement_text,
                    clean_announcement_url,
                    1 if show_shop_preview else 0,
                    1 if show_markets else 0,
                    1 if clean_show_homestead_drops else 0,
                    clean_farm_address,
                    clean_farm_hours,
                    clean_maps_url,
                    clean_contact_email,
                    clean_contact_phone,
                    1 if contact_form_enabled else 0,
                    clean_instagram,
                    clean_facebook,
                    json.dumps(faq),
                    clean_preview_limit,
                    now,
                ),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"The link '{clean_slug}' is already taken. Try another slug.") from exc
    finally:
        conn.close()
    return get_site_settings(merchant_id)


def reorder_site_sections(
    merchant_id: int, sections: list[str] | None
) -> list[str]:
    """Validate, normalize, and persist homepage section order for merchant_id."""
    normalized = (
        list(DEFAULT_SECTION_ORDER)
        if not sections
        else normalize_section_order(sections)
    )
    serialized = json.dumps(normalized)
    now = _now()
    conn = get_connection()
    try:
        m_row = conn.execute(
            "SELECT id FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        if not m_row:
            raise ValueError("Merchant workspace not found.")
        conn.execute(
            """
            INSERT INTO merchant_sites (
                merchant_id, section_order_json, updated_at
            ) VALUES (?, ?, ?)
            ON CONFLICT(merchant_id) DO UPDATE SET
                section_order_json = excluded.section_order_json,
                updated_at = excluded.updated_at
            """,
            (int(merchant_id), serialized, now),
        )
        conn.commit()
    finally:
        conn.close()
    return normalized


def list_site_media(merchant_id: int) -> dict:
    """Return logo, hero, and gallery media metadata (without BLOB data)."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, merchant_id, slot, caption, sort_order, content_type, version, updated_at,
                   focal_x, focal_y, fit_mode, alt_text,
                   CASE WHEN byte_size > 0 THEN byte_size ELSE COALESCE(length(data), 0) END AS byte_size
            FROM merchant_site_media
            WHERE merchant_id = ?
            ORDER BY slot ASC, sort_order ASC, id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
    finally:
        conn.close()

    logo: dict | None = None
    hero: dict | None = None
    gallery: list[dict] = []
    for row in rows:
        item = _media_meta_from_row(row)
        if item["slot"] == "logo":
            logo = item
        elif item["slot"] == "hero":
            hero = item
        elif item["slot"] == "gallery":
            gallery.append(item)
    return {"logo": logo, "hero": hero, "gallery": gallery}


def get_site_media_usage(merchant_id: int) -> dict[str, int]:
    """Return total merchant media storage usage and quota in bytes."""
    conn = get_connection()
    try:
        used = get_merchant_media_usage_bytes(conn, merchant_id)
    finally:
        conn.close()
    return {
        "media_usage_bytes": used,
        "media_quota_bytes": MERCHANT_MEDIA_QUOTA_BYTES,
    }


def save_site_media(
    merchant_id: int,
    slot: str,
    data: bytes,
    caption: str = "",
    *,
    focal_x: object = 50.0,
    focal_y: object = 50.0,
    fit_mode: str | None = None,
    alt_text: str = "",
) -> dict:
    """Validate, compress, and store a website image (logo/hero replace existing; gallery max 6)."""
    clean_slot = str(slot or "").strip().lower()
    if clean_slot not in SITE_MEDIA_SLOTS:
        raise ValueError("Invalid media slot. Choose logo, hero, or gallery.")
    mime, processed = process_uploaded_image(data, clean_slot)

    default_fit = _default_fit_mode_for_slot(clean_slot)
    fx = clamp_focal(focal_x, default=50.0)
    fy = clamp_focal(focal_y, default=50.0)
    fm = normalize_fit_mode(fit_mode, default=default_fit)
    clean_caption = str(caption or "").strip()[:180]
    clean_alt = str(alt_text or "").strip()[:240]
    byte_size = len(processed)
    version = secrets.token_hex(4)
    now = _now()

    conn = get_connection()
    try:
        if clean_slot in ("logo", "hero"):
            prev = conn.execute(
                """
                SELECT COALESCE(SUM(
                    CASE WHEN byte_size > 0 THEN byte_size ELSE COALESCE(length(data), 0) END
                ), 0) AS old_size
                FROM merchant_site_media
                WHERE merchant_id = ? AND slot = ?
                """,
                (int(merchant_id), clean_slot),
            ).fetchone()
            old_size = int(prev["old_size"] or 0) if prev else 0
            check_merchant_media_quota(conn, merchant_id, byte_size, replacing_bytes=old_size)
            conn.execute(
                "DELETE FROM merchant_site_media WHERE merchant_id = ? AND slot = ?",
                (int(merchant_id), clean_slot),
            )
            sort_order = 0
        else:
            count_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(sort_order), -1) AS max_ord"
                " FROM merchant_site_media WHERE merchant_id = ? AND slot = 'gallery'",
                (int(merchant_id),),
            ).fetchone()
            if int(count_row["cnt"] or 0) >= MAX_GALLERY_MEDIA:
                raise ValueError(
                    f"Gallery limit reached (max {MAX_GALLERY_MEDIA} photos). Delete one before uploading another."
                )
            check_merchant_media_quota(conn, merchant_id, byte_size, replacing_bytes=0)
            sort_order = int(count_row["max_ord"]) + 1

        cur = conn.execute(
            """
            INSERT INTO merchant_site_media (
                merchant_id, slot, caption, sort_order, content_type, data, version, updated_at,
                focal_x, focal_y, fit_mode, alt_text, byte_size
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(merchant_id),
                clean_slot,
                clean_caption,
                sort_order,
                mime,
                processed,
                version,
                now,
                fx,
                fy,
                fm,
                clean_alt,
                byte_size,
            ),
        )
        media_id = int(cur.lastrowid)
        _bump_site_updated_at(conn, merchant_id, now)
        conn.commit()
        return {
            "id": media_id,
            "merchant_id": int(merchant_id),
            "slot": clean_slot,
            "caption": clean_caption,
            "alt_text": clean_alt,
            "focal_x": fx,
            "focal_y": fy,
            "fit_mode": fm,
            "byte_size": byte_size,
            "sort_order": sort_order,
            "content_type": mime,
            "version": version,
            "updated_at": now,
            "url": f"/site-media/{media_id}?v={version}",
        }
    finally:
        conn.close()


def update_site_media(
    merchant_id: int,
    media_id: int,
    *,
    focal_x: object = None,
    focal_y: object = None,
    fit_mode: str | None = None,
    caption: str | None = None,
    alt_text: str | None = None,
    data: bytes | None = None,
) -> dict:
    """Update framing, caption/alt text, and/or replace image bytes for a site media item."""
    now = _now()
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT id, merchant_id, slot, caption, sort_order, content_type, version, updated_at,
                   focal_x, focal_y, fit_mode, alt_text,
                   CASE WHEN byte_size > 0 THEN byte_size ELSE COALESCE(length(data), 0) END AS byte_size
            FROM merchant_site_media
            WHERE id = ? AND merchant_id = ?
            """,
            (int(media_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Media item not found.")

        slot = str(row["slot"] or "")
        default_fit = _default_fit_mode_for_slot(slot)
        cur_fx = clamp_focal(row["focal_x"], default=50.0)
        cur_fy = clamp_focal(row["focal_y"], default=50.0)
        cur_fm = normalize_fit_mode(row["fit_mode"], default=default_fit)
        cur_caption = str(row["caption"] or "").strip()
        cur_alt = str(row["alt_text"] or "").strip()
        cur_size = int(row["byte_size"] or 0)
        cur_ct = str(row["content_type"] or "")
        cur_ver = str(row["version"] or "")

        new_fx = (
            clamp_focal(focal_x, default=cur_fx)
            if focal_x is not None and str(focal_x).strip() != ""
            else cur_fx
        )
        new_fy = (
            clamp_focal(focal_y, default=cur_fy)
            if focal_y is not None and str(focal_y).strip() != ""
            else cur_fy
        )
        new_fm = (
            normalize_fit_mode(fit_mode, default=cur_fm)
            if fit_mode is not None and str(fit_mode).strip() != ""
            else cur_fm
        )
        new_caption = str(caption).strip()[:180] if caption is not None else cur_caption
        new_alt = str(alt_text).strip()[:240] if alt_text is not None else cur_alt

        if data is not None and len(data) > 0:
            new_ct, processed = process_uploaded_image(data, slot)
            new_size = len(processed)
            check_merchant_media_quota(conn, merchant_id, new_size, replacing_bytes=cur_size)
            new_ver = secrets.token_hex(4)
            conn.execute(
                """
                UPDATE merchant_site_media
                SET focal_x = ?, focal_y = ?, fit_mode = ?, caption = ?, alt_text = ?,
                    content_type = ?, data = ?, byte_size = ?, version = ?, updated_at = ?
                WHERE id = ? AND merchant_id = ?
                """,
                (
                    new_fx,
                    new_fy,
                    new_fm,
                    new_caption,
                    new_alt,
                    new_ct,
                    processed,
                    new_size,
                    new_ver,
                    now,
                    int(media_id),
                    int(merchant_id),
                ),
            )
        else:
            new_ct = cur_ct
            new_size = cur_size
            new_ver = cur_ver
            conn.execute(
                """
                UPDATE merchant_site_media
                SET focal_x = ?, focal_y = ?, fit_mode = ?, caption = ?, alt_text = ?, updated_at = ?
                WHERE id = ? AND merchant_id = ?
                """,
                (
                    new_fx,
                    new_fy,
                    new_fm,
                    new_caption,
                    new_alt,
                    now,
                    int(media_id),
                    int(merchant_id),
                ),
            )

        _bump_site_updated_at(conn, merchant_id, now)
        conn.commit()
        return {
            "id": int(media_id),
            "merchant_id": int(merchant_id),
            "slot": slot,
            "caption": new_caption,
            "alt_text": new_alt,
            "focal_x": new_fx,
            "focal_y": new_fy,
            "fit_mode": new_fm,
            "byte_size": new_size,
            "sort_order": int(row["sort_order"] or 0),
            "content_type": new_ct,
            "version": new_ver,
            "updated_at": now,
            "url": f"/site-media/{int(media_id)}?v={new_ver}",
        }
    finally:
        conn.close()


def delete_site_media(merchant_id: int, media_id: int) -> str:
    """Delete a website media asset scoped to merchant_id and return its slot."""
    now = _now()
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT slot FROM merchant_site_media WHERE id = ? AND merchant_id = ?",
            (int(media_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Media item not found.")
        slot = str(row["slot"] or "")
        conn.execute(
            "DELETE FROM merchant_site_media WHERE id = ? AND merchant_id = ?",
            (int(media_id), int(merchant_id)),
        )
        _bump_site_updated_at(conn, merchant_id, now)
        conn.commit()
        return slot
    finally:
        conn.close()


def reorder_site_gallery_media(merchant_id: int, media_ids: list[int]) -> list[dict]:
    """Validate and persist sort_order for merchant gallery photos."""
    parsed_ids: list[int] = []
    seen: set[int] = set()
    for raw in media_ids:
        try:
            mid = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid gallery media ID.") from exc
        if mid <= 0:
            raise ValueError("Invalid gallery media ID.")
        if mid not in seen:
            seen.add(mid)
            parsed_ids.append(mid)
    if not parsed_ids:
        raise ValueError("No gallery photos specified.")

    now = _now()
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id
            FROM merchant_site_media
            WHERE merchant_id = ? AND slot = 'gallery'
            ORDER BY sort_order ASC, id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
        existing_ids = [int(r["id"]) for r in rows]
        existing_set = set(existing_ids)
        for mid in parsed_ids:
            if mid not in existing_set:
                raise ValueError("Gallery media item not found.")

        final_order = parsed_ids + [mid for mid in existing_ids if mid not in seen]
        for idx, mid in enumerate(final_order):
            conn.execute(
                """
                UPDATE merchant_site_media
                SET sort_order = ?, updated_at = ?
                WHERE id = ? AND merchant_id = ? AND slot = 'gallery'
                """,
                (idx, now, mid, int(merchant_id)),
            )
        _bump_site_updated_at(conn, merchant_id, now)
        conn.commit()
    finally:
        conn.close()
    return list_site_media(merchant_id)["gallery"]


def get_site_media_blob(media_id: int) -> dict | None:
    """Return site media bytes and visibility flags for GET /site-media/{media_id}."""
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT m.id, m.merchant_id, m.slot, m.caption, m.content_type, m.data,
                   m.version, m.updated_at,
                   COALESCE(mc.shop_enabled, 0) AS shop_enabled,
                   COALESCE(s.site_enabled, 0) AS site_enabled,
                   COALESCE(s.suspended_at, '') AS suspended_at
            FROM merchant_site_media m
            LEFT JOIN merchants mc ON mc.id = m.merchant_id
            LEFT JOIN merchant_sites s ON s.merchant_id = m.merchant_id
            WHERE m.id = ?
            """,
            (int(media_id),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        not_suspended = not str(d.get("suspended_at") or "").strip()
        site_on = bool(int(d.get("site_enabled") or 0))
        shop_on = bool(int(d.get("shop_enabled") or 0))
        slot = str(d.get("slot") or "").strip().lower()
        d["is_public"] = not_suspended and (
            (site_on or shop_on) if slot == "logo" else site_on
        )
        return d
    finally:
        conn.close()


def list_site_marketplaces(merchant_id: int, *, public_only: bool = False) -> list[dict]:
    """List active marketplaces with public site visibility and schedule text."""
    extra = " AND COALESCE(show_on_site, 0) = 1" if public_only else ""
    conn = get_connection()
    try:
        rows = conn.execute(
            f"""
            SELECT id, name, location,
                   COALESCE(show_on_site, 0) AS show_on_site,
                   COALESCE(public_schedule, '') AS public_schedule
            FROM marketplaces
            WHERE merchant_id = ? AND active = 1{extra}
            ORDER BY name ASC, id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "name": str(r["name"] or "").strip(),
                "location": str(r["location"] or "").strip(),
                "show_on_site": bool(int(r["show_on_site"] or 0)),
                "public_schedule": str(r["public_schedule"] or "").strip(),
            }
            for r in rows
        ]
    finally:
        conn.close()


def save_site_marketplaces(
    merchant_id: int, updates: dict[int, tuple[bool, str]]
) -> int:
    """Persist show_on_site and public_schedule for active marketplaces of merchant_id."""
    now = _now()
    conn = get_connection()
    updated = 0
    try:
        for mp_id, (show_on_site, schedule_text) in updates.items():
            clean_sched = str(schedule_text or "").strip()[:300]
            cur = conn.execute(
                """
                UPDATE marketplaces
                SET show_on_site = ?, public_schedule = ?
                WHERE id = ? AND merchant_id = ? AND active = 1
                """,
                (1 if show_on_site else 0, clean_sched, int(mp_id), int(merchant_id)),
            )
            updated += int(cur.rowcount or 0)
        _bump_site_updated_at(conn, merchant_id, now)
        conn.commit()
        return updated
    finally:
        conn.close()


def list_site_inquiries(merchant_id: int, *, limit: int = 100) -> list[dict]:
    """List contact form submissions for a merchant, newest first."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id, merchant_id, sender_name, sender_email, sender_phone,
                   message, status, created_at
            FROM merchant_site_inquiries
            WHERE merchant_id = ?
            ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'read' THEN 1 WHEN 'replied' THEN 2 ELSE 3 END,
                     created_at DESC, id DESC
            LIMIT ?
            """,
            (int(merchant_id), max(1, min(500, int(limit)))),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def count_new_site_inquiries(merchant_id: int) -> int:
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM merchant_site_inquiries"
            " WHERE merchant_id = ? AND status = 'new'",
            (int(merchant_id),),
        ).fetchone()
        return int(row["cnt"] or 0) if row else 0
    finally:
        conn.close()


def update_site_inquiry_status(
    merchant_id: int, inquiry_id: int, status: str
) -> dict:
    clean_status = str(status or "").strip().lower()
    if clean_status not in INQUIRY_STATUSES:
        raise ValueError("Invalid inquiry status.")
    conn = get_connection()
    try:
        cur = conn.execute(
            "UPDATE merchant_site_inquiries SET status = ? WHERE id = ? AND merchant_id = ?",
            (clean_status, int(inquiry_id), int(merchant_id)),
        )
        if not cur.rowcount:
            raise ValueError("Inquiry not found.")
        conn.commit()
        row = conn.execute(
            "SELECT id, merchant_id, sender_name, sender_email, sender_phone, message, status, created_at"
            " FROM merchant_site_inquiries WHERE id = ? AND merchant_id = ?",
            (int(inquiry_id), int(merchant_id)),
        ).fetchone()
        return dict(row)
    finally:
        conn.close()


def delete_site_inquiry(merchant_id: int, inquiry_id: int) -> bool:
    """Delete a contact inquiry scoped to merchant_id. Returns True if deleted."""
    conn = get_connection()
    try:
        cur = conn.execute(
            "DELETE FROM merchant_site_inquiries WHERE id = ? AND merchant_id = ?",
            (int(inquiry_id), int(merchant_id)),
        )
        conn.commit()
        return bool(cur.rowcount)
    finally:
        conn.close()


def forward_inquiry_email(site: dict, inquiry: dict) -> bool:
    """Forward a website inquiry via Resend if RESEND_API_KEY and contact_email are set."""
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    to_addr = str(site.get("contact_email") or "").strip()
    if not api_key or not to_addr or not _is_valid_email(to_addr):
        return False

    from_addr = (
        os.environ.get("RESEND_FROM_EMAIL", "").strip()
        or os.environ.get("CONTACT_FROM_EMAIL", "").strip()
        or "Iron Ledger <onboarding@resend.dev>"
    )
    farm_name = str(
        site.get("effective_name")
        or site.get("display_name")
        or site.get("merchant_name")
        or "Your Farm"
    ).strip()
    sender_name = str(inquiry.get("name") or inquiry.get("sender_name") or "").strip()
    sender_email = str(inquiry.get("email") or inquiry.get("sender_email") or "").strip()
    sender_phone = str(inquiry.get("phone") or inquiry.get("sender_phone") or "").strip()
    message = str(inquiry.get("message") or "").strip()
    manage_url = str(inquiry.get("manage_url") or "").strip()

    lines = [
        f"New inquiry from your {farm_name} website:",
        "",
        f"Name: {sender_name}",
        f"Email: {sender_email}",
    ]
    if sender_phone:
        lines.append(f"Phone: {sender_phone}")
    lines.extend(["", message, ""])
    if manage_url:
        lines.append(f"Manage inquiries: {manage_url}")

    payload: dict[str, object] = {
        "from": from_addr,
        "to": [to_addr],
        "subject": f"[{farm_name}] New website inquiry from {sender_name or 'a visitor'}",
        "text": "\n".join(lines),
    }
    if sender_email and _is_valid_email(sender_email):
        payload["reply_to"] = sender_email

    try:
        import httpx

        resp = httpx.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=5,
        )
        if resp.status_code >= 400:
            logger.warning(
                "Resend inquiry forwarding failed with HTTP %s for merchant %s",
                resp.status_code,
                site.get("merchant_id"),
            )
            return False
        return True
    except Exception:
        logger.warning(
            "Resend inquiry forwarding raised an exception for merchant %s",
            site.get("merchant_id"),
            exc_info=True,
        )
        return False


def count_listed_skus(merchant_id: int) -> int:
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM skus
            WHERE merchant_id = ?
              AND active = 1
              AND COALESCE(listed_on_shop, 0) = 1
              AND COALESCE(item_type, 'product') != 'fee'
            """,
            (int(merchant_id),),
        ).fetchone()
        return int(row["cnt"] or 0) if row else 0
    finally:
        conn.close()


def _count_in_stock_listed_skus(merchant_id: int) -> int:
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM (
                SELECT s.id
                FROM skus s
                LEFT JOIN stock_ledger l ON l.sku_id = s.id
                WHERE s.merchant_id = ?
                  AND s.active = 1
                  AND COALESCE(s.listed_on_shop, 0) = 1
                  AND COALESCE(s.item_type, 'product') != 'fee'
                GROUP BY s.id
                HAVING COALESCE(SUM(l.delta), 0) >= 1
            )
            """,
            (int(merchant_id),),
        ).fetchone()
        return int(row["cnt"] or 0) if row else 0
    finally:
        conn.close()


def _build_site_product_dict(sr: sqlite3.Row | dict) -> dict:
    sell_mode = str(sr["sell_mode"] or "unit")
    raw_on_hand = float(sr["on_hand"] or 0)
    on_hand = fmt_qty(sr["on_hand"])
    low_stock_threshold = fmt_qty(sr["low_stock_threshold"])
    price_cents = int(sr["price_cents"] or 0)
    name = str(sr["name"] or "").strip()
    variant = str(sr["variant_name"] or "").strip()
    promo = build_sku_promo_fields(
        price_cents,
        sr["promo_kind"],
        sr["promo_badge"],
        sr["promo_price_cents"],
    )
    return {
        "id": int(sr["id"]),
        "name": name,
        "variant_name": variant,
        "label": name + (f" · {variant}" if variant else ""),
        "category": str(sr["category"] or "").strip(),
        "price_cents": price_cents,
        "price_dollars": round(price_cents / 100.0, 2),
        "sell_mode": sell_mode,
        "stock_unit": "lb" if sell_mode == "lb_stock_lb" else "units",
        "unit_label": "lb" if sell_mode in ("lb_stock_lb", "lb_stock_unit") else "each",
        "priced_by_weight": sell_mode == "lb_stock_unit",
        "low_stock_threshold": low_stock_threshold,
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
        "in_stock": raw_on_hand >= 1,
        "site_sort_order": int(sr["site_sort_order"] or 0),
        **promo,
    }


def _list_shop_preview_products(
    merchant_id: int, limit: int = DEFAULT_PREVIEW_LIMIT
) -> list[dict]:
    clamped_limit = _clamp_preview_limit(limit, default=DEFAULT_PREVIEW_LIMIT)
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT s.id, s.name, s.variant_name, s.category, s.price_cents,
                   COALESCE(s.sell_mode, 'unit') AS sell_mode,
                   COALESCE(s.low_stock_threshold, 0) AS low_stock_threshold,
                   COALESCE(s.site_sort_order, 0) AS site_sort_order,
                   COALESCE(s.promo_kind, '') AS promo_kind,
                   COALESCE(s.promo_badge, '') AS promo_badge,
                   s.promo_price_cents,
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
            HAVING COALESCE(SUM(l.delta), 0) >= 1
            ORDER BY CASE WHEN COALESCE(s.site_sort_order, 0) > 0 THEN 0 ELSE 1 END,
                     s.site_sort_order ASC,
                     s.category ASC,
                     s.name ASC,
                     s.variant_name ASC
            LIMIT ?
            """,
            (int(merchant_id), clamped_limit),
        ).fetchall()
    finally:
        conn.close()

    return [_build_site_product_dict(sr) for sr in rows]


def list_shop_products_for_website_admin(merchant_id: int) -> list[dict]:
    """Return all active listed_on_shop SKUs (including 0-stock) ordered by site_sort_order."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT s.id, s.name, s.variant_name, s.category, s.price_cents,
                   COALESCE(s.sell_mode, 'unit') AS sell_mode,
                   COALESCE(s.low_stock_threshold, 0) AS low_stock_threshold,
                   COALESCE(s.site_sort_order, 0) AS site_sort_order,
                   COALESCE(s.promo_kind, '') AS promo_kind,
                   COALESCE(s.promo_badge, '') AS promo_badge,
                   s.promo_price_cents,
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
            (int(merchant_id),),
        ).fetchall()
    finally:
        conn.close()

    return [_build_site_product_dict(sr) for sr in rows]


def reorder_site_products(merchant_id: int, sku_ids: list[int]) -> list[int]:
    """Validate and persist site_sort_order (1..N) for listed SKUs of merchant_id."""
    parsed_ids: list[int] = []
    seen: set[int] = set()
    for raw in sku_ids:
        if isinstance(raw, bool):
            raise ValueError("Invalid product ID.")
        try:
            sid = int(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid product ID.") from exc
        if sid <= 0:
            raise ValueError("Invalid product ID.")
        if sid not in seen:
            seen.add(sid)
            parsed_ids.append(sid)
    if not parsed_ids:
        raise ValueError("No products specified.")

    now = _now()
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT id
            FROM skus
            WHERE merchant_id = ?
              AND active = 1
              AND COALESCE(listed_on_shop, 0) = 1
              AND COALESCE(item_type, 'product') != 'fee'
            ORDER BY CASE WHEN COALESCE(site_sort_order, 0) > 0 THEN 0 ELSE 1 END,
                     site_sort_order ASC,
                     category ASC,
                     name ASC,
                     variant_name ASC,
                     id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
        existing_ids = [int(r["id"]) for r in rows]
        existing_set = set(existing_ids)
        for sid in parsed_ids:
            if sid not in existing_set:
                raise ValueError("Product not found.")

        final_order = parsed_ids + [sid for sid in existing_ids if sid not in seen]
        for idx, sid in enumerate(final_order, start=1):
            conn.execute(
                """
                UPDATE skus
                SET site_sort_order = ?, updated_at = ?
                WHERE id = ? AND merchant_id = ?
                """,
                (idx, now, sid, int(merchant_id)),
            )
        _bump_site_updated_at(conn, merchant_id, now)
        conn.commit()
    finally:
        conn.close()
    return final_order


def update_sku_site_promo(
    merchant_id: int,
    sku_id: int,
    promo_kind: str = "",
    promo_badge: str = "",
    promo_price_dollars: str | float | None = None,
) -> dict:
    """Validate and persist promotion badge and optional deal price for a merchant SKU."""
    clean_kind = str(promo_kind or "").strip().lower()
    if clean_kind not in PROMO_KINDS:
        raise ValueError("Invalid promotion type. Choose normal, featured, or hot_deal.")

    now = _now()
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT id, price_cents
            FROM skus
            WHERE id = ? AND merchant_id = ? AND active = 1
            """,
            (int(sku_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise LookupError("Product not found.")

        price_cents = int(row["price_cents"] or 0)
        if clean_kind == "":
            clean_badge = ""
            promo_price_cents: int | None = None
        else:
            clean_badge = str(promo_badge or "").strip()[:MAX_PROMO_BADGE_LEN]
            if isinstance(promo_price_dollars, bool):
                raise ValueError("Deal price must be a valid dollar amount.")
            raw_price = (
                ""
                if promo_price_dollars is None
                else str(promo_price_dollars).strip()
            )
            if raw_price:
                if raw_price.startswith("$"):
                    raw_price = raw_price[1:].strip()
                try:
                    dec = Decimal(raw_price)
                except (InvalidOperation, ValueError) as exc:
                    raise ValueError("Deal price must be a valid dollar amount.") from exc
                if not dec.is_finite():
                    raise ValueError("Deal price must be a valid dollar amount.")
                cents = int(
                    (dec * Decimal("100")).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
                if cents < 0:
                    raise ValueError("Deal price cannot be negative.")
                if cents >= price_cents:
                    raise ValueError(
                        f"Deal price must be lower than the regular price (${price_cents / 100:.2f})."
                    )
                promo_price_cents = cents
            else:
                promo_price_cents = None

        conn.execute(
            """
            UPDATE skus
            SET promo_kind = ?, promo_badge = ?, promo_price_cents = ?, updated_at = ?
            WHERE id = ? AND merchant_id = ?
            """,
            (
                clean_kind,
                clean_badge,
                promo_price_cents,
                now,
                int(sku_id),
                int(merchant_id),
            ),
        )
        _bump_site_updated_at(conn, merchant_id, now)
        conn.commit()

        updated_row = conn.execute(
            """
            SELECT s.id, s.name, s.variant_name, s.category, s.price_cents,
                   COALESCE(s.sell_mode, 'unit') AS sell_mode,
                   COALESCE(s.low_stock_threshold, 0) AS low_stock_threshold,
                   COALESCE(s.site_sort_order, 0) AS site_sort_order,
                   COALESCE(s.promo_kind, '') AS promo_kind,
                   COALESCE(s.promo_badge, '') AS promo_badge,
                   s.promo_price_cents,
                   COALESCE(s.photo_version, '') AS photo_version,
                   COALESCE(p.focal_x, 50) AS photo_focal_x,
                   COALESCE(p.focal_y, 50) AS photo_focal_y,
                   COALESCE(NULLIF(p.fit_mode, ''), 'cover') AS photo_fit_mode,
                   COALESCE(p.local_override, 1) AS photo_local_override,
                   COALESCE(SUM(l.delta), 0) AS on_hand
            FROM skus s
            LEFT JOIN stock_ledger l ON l.sku_id = s.id
            LEFT JOIN sku_photos p ON p.sku_id = s.id
            WHERE s.id = ? AND s.merchant_id = ?
            GROUP BY s.id
            """,
            (int(sku_id), int(merchant_id)),
        ).fetchone()
        return _build_site_product_dict(updated_row)
    finally:
        conn.close()


def _compute_public_site_etag(
    site: dict,
    media: dict,
    shop_products: list[dict],
    public_markets: list[dict],
    total_listed_count: int = 0,
    homestead_drops: list[dict] | None = None,
) -> str:
    def _media_sig(item: dict | None) -> tuple | str:
        if not item:
            return ""
        return (
            item["id"],
            item["version"],
            item["caption"],
            item.get("alt_text", ""),
            item.get("focal_x", 50.0),
            item.get("focal_y", 50.0),
            item.get("fit_mode", "cover"),
        )

    payload = {
        "site": site,
        "media": {
            "logo": _media_sig(media["logo"]),
            "hero": _media_sig(media["hero"]),
            "gallery": [_media_sig(g) for g in media["gallery"]],
        },
        "products": [
            (
                p["id"],
                p["label"],
                p["price_cents"],
                p.get("site_sort_order", 0),
                p.get("promo_kind", ""),
                p.get("promo_badge", ""),
                p.get("effective_price_cents", p["price_cents"]),
                p["photo_version"],
                p.get("photo_focal_x", 50.0),
                p.get("photo_focal_y", 50.0),
                p.get("photo_fit_mode", "cover"),
                p["on_hand"],
                p.get("low_stock_threshold", 0),
            )
            for p in shop_products
        ],
        "total_listed_count": int(total_listed_count),
        "markets": [
            (m["id"], m["name"], m["location"], m["public_schedule"])
            for m in public_markets
        ],
        "homestead_drops": [
            (
                d.get("batch_id"),
                d.get("kind"),
                d.get("slug"),
                d.get("name"),
                d.get("status_label"),
                d.get("harvest_date"),
                d.get("pickup_date"),
                d.get("available_count"),
                d.get("url"),
            )
            for d in (homestead_drops or [])
        ],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:20]
    return f'"{digest}"'


def get_public_site_by_slug(
    slug: str,
    *,
    allow_unpublished: bool = False,
    allow_suspended: bool = False,
) -> dict | None:
    """Return full public website payload and ETag for an enabled, non-suspended farm site."""
    clean_slug = str(slug or "").strip().lower()
    if not clean_slug:
        return None
    clauses = ["LOWER(m.shop_slug) = ?"]
    if not allow_unpublished:
        clauses.append("COALESCE(s.site_enabled, 0) = 1")
    if not allow_suspended:
        clauses.append("COALESCE(s.suspended_at, '') = ''")
    where_clause = "WHERE " + " AND ".join(clauses)

    conn = get_connection()
    try:
        row = conn.execute(
            _site_select_sql(where_clause),
            (clean_slug,),
        ).fetchone()
        if not row:
            return None
        site = _build_site_dict(row, public_view=True)
        homestead_drops: list[dict] = []
        if site.get("show_homestead_drops", True):
            try:
                homestead_drops = list_public_homestead_drops_for_merchant(
                    conn, site["merchant_id"]
                )
            except Exception:
                logger.warning(
                    "Failed to load Homestead drops for merchant %s",
                    site["merchant_id"],
                    exc_info=True,
                )
                homestead_drops = []
    finally:
        conn.close()

    merchant_id = site["merchant_id"]
    media = list_site_media(merchant_id)
    preview_limit = _clamp_preview_limit(
        site.get("preview_limit"), default=DEFAULT_PREVIEW_LIMIT
    )
    if site["show_shop_preview"]:
        shop_products = _list_shop_preview_products(merchant_id, limit=preview_limit)
        total_listed_count = _count_in_stock_listed_skus(merchant_id)
    else:
        shop_products = []
        total_listed_count = 0
    preview_categories = sorted(
        {p["category"] for p in shop_products if p.get("category")}
    )
    has_hot_deals = any(p.get("promo_kind") == "hot_deal" for p in shop_products)
    has_featured = any(p.get("promo_kind") == "featured" for p in shop_products)
    public_markets = list_site_marketplaces(merchant_id, public_only=True) if site["show_markets"] else []
    etag = _compute_public_site_etag(
        site,
        media,
        shop_products,
        public_markets,
        total_listed_count=total_listed_count,
        homestead_drops=homestead_drops,
    )

    return {
        "site": site,
        "logo_media": media["logo"],
        "hero_media": media["hero"],
        "gallery_media": media["gallery"],
        "shop_products": shop_products,
        "preview_categories": preview_categories,
        "has_hot_deals": has_hot_deals,
        "has_featured": has_featured,
        "total_listed_count": total_listed_count,
        "public_markets": public_markets,
        "homestead_drops": homestead_drops,
        "etag": etag,
    }


def submit_site_inquiry(
    slug: str,
    *,
    name: str,
    email: str,
    phone: str = "",
    message: str,
    client_ip: str = "",
    manage_url: str = "",
) -> dict:
    """Validate, rate-limit, and store a public contact inquiry."""
    clean_slug = str(slug or "").strip().lower()
    if not clean_slug:
        raise LookupError("Farm website not found.")

    clean_ip = str(client_ip or "").strip()[:64]
    clean_name = str(name or "").strip()[:120]
    clean_email = str(email or "").strip()[:120]
    clean_phone = str(phone or "").strip()[:40]
    clean_message = str(message or "").strip()[:4000]

    now_dt = datetime.utcnow().replace(microsecond=0)
    now_iso = now_dt.isoformat(timespec="seconds")
    window_start = (now_dt - timedelta(seconds=CONTACT_RATE_WINDOW_SECONDS)).isoformat(
        timespec="seconds"
    )

    conn = get_connection()
    try:
        site_row = conn.execute(
            """
            SELECT m.id AS merchant_id,
                   m.name AS merchant_name,
                   COALESCE(s.site_enabled, 0) AS site_enabled,
                   COALESCE(s.suspended_at, '') AS suspended_at,
                   COALESCE(s.display_name, '') AS display_name,
                   COALESCE(s.contact_email, '') AS contact_email,
                   COALESCE(s.contact_form_enabled, 1) AS contact_form_enabled
            FROM merchants m
            LEFT JOIN merchant_sites s ON s.merchant_id = m.id
            WHERE LOWER(m.shop_slug) = ?
            """,
            (clean_slug,),
        ).fetchone()
        if (
            not site_row
            or not int(site_row["site_enabled"] or 0)
            or str(site_row["suspended_at"] or "").strip()
        ):
            raise LookupError("Farm website not found.")
        if not int(site_row["contact_form_enabled"]):
            raise ValueError("Contact form is disabled for this farm.")

        merchant_id = int(site_row["merchant_id"])
        merchant_name = str(site_row["merchant_name"] or "").strip()
        display_name = str(site_row["display_name"] or "").strip()
        contact_email = str(site_row["contact_email"] or "").strip()

        if clean_ip:
            rl_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM merchant_site_inquiries
                WHERE client_ip = ? AND created_at >= ?
                """,
                (clean_ip, window_start),
            ).fetchone()
            if int(rl_row["cnt"] or 0) >= CONTACT_RATE_LIMIT:
                raise InquiryRateLimitError(
                    "Too many inquiries sent from this connection. Please wait a few minutes and try again."
                )

        if not clean_name:
            raise ValueError("Please enter your name.")
        if not clean_email or "@" not in clean_email or not _is_valid_email(clean_email):
            raise ValueError("Please enter a valid email address.")
        if not clean_message:
            raise ValueError("Please enter a message.")

        conn.execute(
            """
            INSERT INTO merchant_site_inquiries (
                merchant_id, sender_name, sender_email, sender_phone,
                message, status, client_ip, created_at
            ) VALUES (?, ?, ?, ?, ?, 'new', ?, ?)
            """,
            (merchant_id, clean_name, clean_email, clean_phone, clean_message, clean_ip, now_iso),
        )
        conn.commit()
    finally:
        conn.close()

    record_site_stat(merchant_id, "contact_submits")

    if not is_demo_request():
        try:
            preview = clean_message if len(clean_message) <= 180 else clean_message[:177] + "..."
            notify_merchant_ntfy_async(
                merchant_id,
                f"New Website Inquiry from {clean_name}",
                f"{clean_email}" + (f" · {clean_phone}" if clean_phone else "") + f"\n{preview}",
                click_url=manage_url,
                tags="envelope,seedling",
            )
        except Exception:
            pass
        forward_inquiry_email(
            {
                "merchant_id": merchant_id,
                "merchant_name": merchant_name,
                "display_name": display_name,
                "effective_name": display_name or merchant_name,
                "contact_email": contact_email,
            },
            {
                "name": clean_name,
                "email": clean_email,
                "phone": clean_phone,
                "message": clean_message,
                "manage_url": manage_url,
            },
        )

    return {"ok": True}


def _check_subscribe_rate_limit(client_ip: str) -> None:
    clean_ip = str(client_ip or "").strip()[:64]
    if not clean_ip:
        return
    now = time.monotonic()
    cutoff = now - SUBSCRIBE_RATE_WINDOW_SECONDS
    with _SUBSCRIBE_RL_LOCK:
        if len(_SUBSCRIBE_RL_BUCKETS) > 1000:
            stale = [
                k for k, ts in _SUBSCRIBE_RL_BUCKETS.items() if not ts or ts[-1] < cutoff
            ]
            for k in stale:
                _SUBSCRIBE_RL_BUCKETS.pop(k, None)
        timestamps = [t for t in _SUBSCRIBE_RL_BUCKETS.get(clean_ip, []) if t >= cutoff]
        if len(timestamps) >= SUBSCRIBE_RATE_LIMIT:
            _SUBSCRIBE_RL_BUCKETS[clean_ip] = timestamps
            raise SubscriberRateLimitError(
                "Too many signup attempts from this connection. Please wait a few minutes and try again."
            )
        timestamps.append(now)
        _SUBSCRIBE_RL_BUCKETS[clean_ip] = timestamps


def _validate_subscriber_email(email: str) -> str:
    clean = str(email or "").strip().lower()
    if (
        not clean
        or len(clean) > 120
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in clean)
        or any(ch.isspace() for ch in clean)
        or not _is_valid_email(clean)
    ):
        raise ValueError("Please enter a valid email address.")
    return clean


def subscribe_site_drop_alerts(
    slug: str,
    email: str,
    name: str = "",
    client_ip: str = "",
    honeypot: str = "",
) -> dict:
    """Validate, rate-limit, and subscribe an email to a farm's drop-alert mailing list."""
    clean_slug = str(slug or "").strip().lower()
    if not clean_slug:
        raise LookupError("Farm website not found.")

    conn = get_connection()
    try:
        site_row = conn.execute(
            """
            SELECT m.id AS merchant_id,
                   COALESCE(s.site_enabled, 0) AS site_enabled,
                   COALESCE(s.suspended_at, '') AS suspended_at
            FROM merchants m
            LEFT JOIN merchant_sites s ON s.merchant_id = m.id
            WHERE LOWER(m.shop_slug) = ?
            """,
            (clean_slug,),
        ).fetchone()
        if (
            not site_row
            or not int(site_row["site_enabled"] or 0)
            or str(site_row["suspended_at"] or "").strip()
        ):
            raise LookupError("Farm website not found.")

        if str(honeypot or "").strip():
            return {
                "ok": True,
                "subscribed": True,
                "message": "You're on the drop-alert list!",
            }

        _check_subscribe_rate_limit(client_ip)
        clean_email = _validate_subscriber_email(email)
        clean_name = re.sub(r"[\x00-\x1f\x7f]+", " ", str(name or "")).strip()[:100]
        merchant_id = int(site_row["merchant_id"])
        now_iso = _now_iso()

        existing = conn.execute(
            """
            SELECT id, name, unsubscribe_token, unsubscribed_at
            FROM merchant_site_subscribers
            WHERE merchant_id = ? AND LOWER(email) = ?
            """,
            (merchant_id, clean_email),
        ).fetchone()
        should_record_stat = False
        if existing:
            was_unsubscribed = bool(str(existing["unsubscribed_at"] or "").strip())
            new_name = clean_name if clean_name else str(existing["name"] or "")
            token = (
                str(existing["unsubscribe_token"] or "").strip()
                or secrets.token_urlsafe(24)
            )
            conn.execute(
                """
                UPDATE merchant_site_subscribers
                SET email = ?, name = ?, unsubscribe_token = ?, unsubscribed_at = ''
                WHERE id = ? AND merchant_id = ?
                """,
                (clean_email, new_name, token, int(existing["id"]), merchant_id),
            )
            should_record_stat = was_unsubscribed
        else:
            token = secrets.token_urlsafe(24)
            conn.execute(
                """
                INSERT INTO merchant_site_subscribers (
                    merchant_id, email, name, unsubscribe_token, created_at, unsubscribed_at
                ) VALUES (?, ?, ?, ?, ?, '')
                """,
                (merchant_id, clean_email, clean_name, token, now_iso),
            )
            should_record_stat = True
        conn.commit()
    finally:
        conn.close()

    if should_record_stat:
        record_site_stat(merchant_id, "drop_signups")

    return {
        "ok": True,
        "subscribed": True,
        "message": "You're on the drop-alert list!",
    }


def unsubscribe_site_drop_alerts(slug: str, token: str) -> dict | None:
    """Unsubscribe a drop-alert subscriber matching slug and constant-time unsubscribe_token."""
    clean_slug = str(slug or "").strip().lower()
    clean_token = str(token or "").strip()
    if not clean_slug or not clean_token:
        return None

    conn = get_connection()
    try:
        m_row = conn.execute(
            """
            SELECT m.id AS merchant_id,
                   m.name AS merchant_name,
                   COALESCE(s.display_name, '') AS display_name
            FROM merchants m
            LEFT JOIN merchant_sites s ON s.merchant_id = m.id
            WHERE LOWER(m.shop_slug) = ?
            """,
            (clean_slug,),
        ).fetchone()
        if not m_row:
            return None

        merchant_id = int(m_row["merchant_id"])
        farm_name = (
            str(m_row["display_name"] or "").strip()
            or str(m_row["merchant_name"] or "").strip()
        )
        rows = conn.execute(
            """
            SELECT id, email, unsubscribe_token, unsubscribed_at
            FROM merchant_site_subscribers
            WHERE merchant_id = ?
            """,
            (merchant_id,),
        ).fetchall()
        matched = None
        for r in rows:
            stored = str(r["unsubscribe_token"] or "")
            if stored and hmac.compare_digest(stored, clean_token):
                matched = r
        if not matched:
            return None

        if not str(matched["unsubscribed_at"] or "").strip():
            conn.execute(
                """
                UPDATE merchant_site_subscribers
                SET unsubscribed_at = ?
                WHERE id = ? AND merchant_id = ?
                """,
                (_now_iso(), int(matched["id"]), merchant_id),
            )
            conn.commit()
        return {
            "ok": True,
            "email": str(matched["email"]),
            "farm_name": farm_name,
        }
    finally:
        conn.close()


def list_site_subscribers(
    merchant_id: int, *, active_only: bool = True
) -> list[dict]:
    """List drop-alert subscribers for merchant_id, newest first."""
    active_clause = " AND COALESCE(unsubscribed_at, '') = ''" if active_only else ""
    conn = get_connection()
    try:
        rows = conn.execute(
            f"""
            SELECT id, email, name, created_at, unsubscribed_at
            FROM merchant_site_subscribers
            WHERE merchant_id = ?{active_clause}
            ORDER BY created_at DESC, id DESC
            """,
            (int(merchant_id),),
        ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "email": str(r["email"] or ""),
                "name": str(r["name"] or ""),
                "created_at": str(r["created_at"] or ""),
                "unsubscribed_at": str(r["unsubscribed_at"] or ""),
            }
            for r in rows
        ]
    finally:
        conn.close()
