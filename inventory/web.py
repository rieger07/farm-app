"""Shared FastAPI request context, templates, auth cookies, and date-range helpers."""

from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from inventory import billing, sync
from inventory.marketplaces import marketplace_utc_windows
from inventory.merchants import (
    can_access,
    get_cogs_enabled,
    get_membership,
    get_merchant_timezone,
    home_page,
    list_user_merchants,
)
from inventory.sales import money
from shared.auth import create_user_session, get_user_by_session_token
from shared.db import is_demo_request
from shared.demo import demo_reset_hours, get_demo_user, homestead_demo_url
from shared.tz import (
    active_tz,
    local_date_to_utc_iso,
    local_today_iso,
    reset_request_tz,
    safe_timezone_name,
    set_request_tz,
    utc_to_local,
)


BASE = Path(__file__).parent
COOKIE = "inv_session"
MERCHANT_COOKIE = "inv_merchant"
SESSION_DAYS = 90  # long-lived so staff stay logged in at the stall


def asset(name: str) -> str:
    """URL for a static file with a version query so a new deploy busts every cache."""
    try:
        version = int((BASE / "static" / name).stat().st_mtime)
    except OSError:
        version = 0
    return f"/static/{name}?v={version}"


def money_mills(mills: int | float | None) -> str:
    """Format integer mills (1000 mills = $1.00) with 3 decimals only when sub-cent precision is present."""
    val = round(float(mills or 0))
    sign = "-" if val < 0 else ""
    abs_v = abs(val)
    if abs_v % 10 != 0:
        return f"{sign}${abs_v / 1000:,.3f}"
    return f"{sign}${abs_v / 1000:,.2f}"


templates = Jinja2Templates(directory=BASE / "templates")
templates.env.filters["money"] = money
templates.env.filters["money_mills"] = money_mills
templates.env.globals["asset"] = asset


def local_tz(merchant_id: int | None = None) -> ZoneInfo:
    if merchant_id is not None:
        return ZoneInfo(get_merchant_timezone(int(merchant_id)))
    return active_tz()


def utc_bounds(d0: date, d1: date, tz: ZoneInfo | None = None) -> tuple[str, str]:
    """UTC ISO bounds [start, end) for the local dates d0 (inclusive) to d1 (exclusive)."""
    target_tz = tz or local_tz()
    return local_date_to_utc_iso(d0, target_tz), local_date_to_utc_iso(d1, target_tz)


def to_local(occurred_at: str, tz: ZoneInfo | None = None) -> datetime:
    return utc_to_local(occurred_at, tz or local_tz())


def local_input_to_utc_iso(raw: str, tz: ZoneInfo | None = None) -> str:
    """Parse a local HTML datetime-local string into a naive UTC ISO seconds string."""
    txt = (raw or "").strip()
    if not txt:
        raise ValueError("Date & time is required.")
    dt = datetime.fromisoformat(txt)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz or local_tz())
    return dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def format_last_sync(iso_ts: str | None, tz: ZoneInfo | None = None) -> str:
    """Format an ISO UTC timestamp as a human-readable relative + local time string."""
    if not iso_ts:
        return "Never"
    try:
        target_tz = tz or local_tz()
        local_dt = to_local(iso_ts, target_tz)
        now_local = datetime.now(target_tz)
        diff_sec = max(0, int((now_local - local_dt).total_seconds()))
        if diff_sec < 60:
            rel = "just now"
        elif diff_sec < 3600:
            rel = f"{diff_sec // 60} min ago"
        elif diff_sec < 86400:
            hrs = diff_sec // 3600
            rel = f"{hrs} hr ago" if hrs == 1 else f"{hrs} hrs ago"
        else:
            days = diff_sec // 86400
            rel = f"{days} day ago" if days == 1 else f"{days} days ago"
        time_str = local_dt.strftime("%-I:%M %p")
        if local_dt.date() != now_local.date():
            time_str = f"{local_dt.strftime('%b %-d')}, {time_str}"
        return f"{rel} ({time_str})"
    except Exception:
        return str(iso_ts)


def _parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return None


MAX_RANGE_DAYS = 366


def resolve_range(
    period: str,
    date_from: str = "",
    date_to: str = "",
    market_date: str = "",
    tz: ZoneInfo | None = None,
) -> dict:
    """Turn a period choice into local date bounds plus the window the chart covers."""
    today = datetime.now(tz or local_tz()).date()
    one = timedelta(days=1)
    if period == "day":
        d = _parse_date(market_date)
        if d:
            return {
                "period": "day",
                "label": d.strftime("%a %b %-d, %Y"),
                "start": d,
                "end": d + one,
                "chart_start": max(d - timedelta(days=6), d - timedelta(days=6)),
                "chart_end": d + one,
                "date_from": d.isoformat(),
                "date_to": d.isoformat(),
                "market_date": d.isoformat(),
            }
        period = "today"
    if period == "custom":
        d0, d1 = _parse_date(date_from), _parse_date(date_to)
        if d0 and d1:
            if d0 > d1:
                d0, d1 = d1, d0
            start, end = max(d0, d1 - timedelta(days=MAX_RANGE_DAYS - 1)), d1 + one
            label = (
                start.strftime("%b %-d, %Y") if start == d1
                else f"{start.strftime('%b %-d, %Y')} – {d1.strftime('%b %-d, %Y')}"
            )
            return {"period": "custom", "label": label, "start": start, "end": end,
                    "chart_start": start, "chart_end": end,
                    "date_from": start.isoformat(), "date_to": d1.isoformat(),
                    "market_date": ""}
        period = "week"  # incomplete custom range: fall back
    if period == "yesterday":
        start, end, label = today - one, today, "Yesterday"
    elif period == "month":
        start, end, label = today - timedelta(days=29), today + one, "Last 30 days"
    elif period == "quarter":
        start, end, label = today - timedelta(days=89), today + one, "Last 90 days"
    elif period == "all":
        start, end, label = date(2020, 1, 1), today + one, "All time"
    elif period == "week":
        start, end, label = today - timedelta(days=6), today + one, "Last 7 days"
    else:
        period, start, end, label = "today", today, today + one, "Today"
    if period in ("today", "yesterday"):
        chart_start, chart_end = today - timedelta(days=6), today + one
    elif period == "all":
        chart_start, chart_end = today - timedelta(days=89), today + one
    else:
        chart_start, chart_end = start, end
    return {"period": period, "label": label, "start": start, "end": end,
            "chart_start": chart_start, "chart_end": chart_end,
            "date_from": start.isoformat(), "date_to": (end - one).isoformat(),
            "market_date": ""}


def chart_granularity(chart_start: date, chart_end: date) -> str:
    """Choose chart bucket granularity ('day' | 'week' | 'month' | 'quarter' | 'year') from span."""
    n = (chart_end - chart_start).days
    if n <= 31:
        return "day"
    if n <= 120:
        return "week"
    if n <= 735:
        return "month"
    if n <= 1830:
        return "quarter"
    return "year"


def chart_buckets(
    chart_start: date, chart_end: date, tz: ZoneInfo | None = None
) -> list[dict]:
    """Adaptive buckets (day, week, month, quarter, or year) with unambiguous year labels."""
    today = datetime.now(tz or local_tz()).date()
    n = max(1, (chart_end - chart_start).days)
    last_day = max(chart_start, chart_end - timedelta(days=1))
    multi_year = chart_start.year != last_day.year
    granularity = chart_granularity(chart_start, chart_end)
    out: list[dict] = []
    d = chart_start
    prev_year: int | None = None

    if granularity == "month":
        approx_months = (last_day.year - chart_start.year) * 12 + (last_day.month - chart_start.month) + 1
        while d < chart_end:
            nxt_m = d.month + 1
            nxt_y = d.year + (1 if nxt_m > 12 else 0)
            nxt_m = 1 if nxt_m > 12 else nxt_m
            nxt = min(date(nxt_y, nxt_m, 1), chart_end)
            show_yr = (
                (not out and (d.year != today.year or multi_year))
                or d.month == 1
                or (prev_year is not None and d.year != prev_year)
                or (multi_year and approx_months <= 14)
            )
            label = d.strftime("%b '%y") if show_yr else d.strftime("%b")
            title = d.strftime("%B %Y")
            out.append({"d0": d, "d1": nxt, "label": label, "title": title})
            prev_year = d.year
            d = nxt
        return out

    if granularity == "quarter":
        while d < chart_end:
            cur_q = (d.month - 1) // 3
            nxt_m = (cur_q + 1) * 3 + 1
            nxt_y = d.year + (1 if nxt_m > 12 else 0)
            nxt_m = 1 if nxt_m > 12 else nxt_m
            nxt = min(date(nxt_y, nxt_m, 1), chart_end)
            q_num = cur_q + 1
            out.append({
                "d0": d,
                "d1": nxt,
                "label": f"Q{q_num} '{d.year % 100:02d}",
                "title": f"Q{q_num} {d.year}",
            })
            d = nxt
        return out

    if granularity == "year":
        while d < chart_end:
            nxt = min(date(d.year + 1, 1, 1), chart_end)
            out.append({"d0": d, "d1": nxt, "label": str(d.year), "title": str(d.year)})
            d = nxt
        return out

    step = 1 if granularity == "day" else 7
    while d < chart_end:
        nxt = min(d + timedelta(days=step), chart_end)
        if step == 7:
            show_yr = (
                (not out and (d.year != today.year or multi_year))
                or (prev_year is not None and d.year != prev_year)
            )
            label = d.strftime("%b %-d '%y") if show_yr else d.strftime("%b %-d")
            title = f"Week of {d.strftime('%b %-d, %Y')}"
        else:
            label = d.strftime("%a") if n <= 7 else d.strftime("%-d")
            title = (
                d.strftime("%a %b %-d, %Y")
                if (multi_year or d.year != today.year)
                else d.strftime("%a %b %-d")
            )
        out.append({"d0": d, "d1": nxt, "label": label, "title": title})
        prev_year = d.year
        d = nxt
    return out


class Ctx:
    def __init__(self, user: dict, membership: dict | None, workspaces: list[dict]):
        self.user = user
        self.membership = membership or {
            "merchant_id": 0,
            "merchant_name": "No Workspace",
            "role": "owner" if user.get("is_admin") else "staff",
        }
        self.workspaces = workspaces

    @property
    def is_admin(self) -> bool:
        return bool(self.user.get("is_admin"))

    @property
    def role(self) -> str:
        return self.membership["role"]

    @property
    def merchant_id(self) -> int:
        return int(self.membership["merchant_id"])

    @property
    def timezone(self) -> str:
        return safe_timezone_name(self.membership.get("timezone"))


class NeedsLogin(Exception):
    pass


class Forbidden(Exception):
    def __init__(self, redirect: str):
        self.redirect = redirect


def _resolve_ctx(request: Request) -> Ctx:
    if is_demo_request():
        demo_u = get_demo_user()
        if not demo_u:
            raise NeedsLogin()
        membership = get_membership(demo_u["id"], is_admin=False)
        workspaces = list_user_merchants(demo_u["id"], is_admin=False)
        return Ctx(demo_u, membership, workspaces)
    user = get_user_by_session_token(request.cookies.get(COOKIE, ""))
    if not user:
        raise NeedsLogin()
    raw_mid = request.cookies.get(MERCHANT_COOKIE, "")
    preferred_mid = int(raw_mid) if raw_mid.isdigit() else None
    is_admin = bool(user.get("is_admin"))
    membership = get_membership(user["id"], merchant_id=preferred_mid, is_admin=is_admin)
    if not membership and not is_admin:
        raise NeedsLogin()
    workspaces = list_user_merchants(user["id"], is_admin=is_admin)
    return Ctx(user, membership, workspaces)


async def current_ctx(request: Request):
    ctx = _resolve_ctx(request)
    tok = set_request_tz(ctx.timezone) if ctx.merchant_id else None
    try:
        yield ctx
    finally:
        if tok is not None:
            reset_request_tz(tok)


def require(page: str):
    def dep(ctx: Ctx = Depends(current_ctx)) -> Ctx:
        if page == "admin":
            if not ctx.is_admin:
                raise Forbidden("/" + home_page(ctx.role).replace("_", "-"))
            return ctx
        if ctx.merchant_id == 0 and ctx.is_admin:
            raise Forbidden("/admin")
        if page != "billing" and not ctx.is_admin:
            sub = billing.get_subscription(ctx.merchant_id)
            allowed, _ = billing.is_access_allowed(sub)
            if not allowed:
                raise Forbidden("/billing")
        if page != "billing" and not can_access(ctx.role, page):
            raise Forbidden("/" + home_page(ctx.role).replace("_", "-"))
        if page == "costs" and not get_cogs_enabled(ctx.merchant_id):
            raise Forbidden("/settings#product-costs")
        return ctx

    return dep


def render(request: Request, name: str, ctx: Ctx, active: str, **extra):
    nav = []
    cogs_enabled = get_cogs_enabled(ctx.merchant_id) if ctx.merchant_id else False
    if ctx.merchant_id != 0:
        nav.extend(
            (k, label, path)
            for k, label, path in (
                ("inventory", "Inventory", "/inventory"),
                ("sales", "Sales", "/sales"),
                ("insights", "Insights", "/insights"),
                ("costs", "Costs", "/costs"),
                ("market_day", "Market day", "/market-day"),
                ("farm_stand", "Farm stand", "/farm-stand"),
                ("website", "Website", "/website"),
                ("quick_sale", "Quick sale", "/quick-sale"),
                ("settings", "Settings", "/settings"),
            )
            if can_access(ctx.role, k) and (k != "costs" or cogs_enabled)
        )
    if ctx.is_admin:
        nav.append(("admin", "Admin", "/admin"))
    sub = billing.get_subscription(ctx.merchant_id) if ctx.merchant_id else None
    _, grace_flag = billing.is_access_allowed(sub) if sub else (True, "")
    return templates.TemplateResponse(
        request,
        name,
        {
            "ctx": ctx,
            "active": active,
            "cogs_enabled": cogs_enabled,
            "zettle_connected": sync.is_connected(ctx.merchant_id) if ctx.merchant_id else False,
            "billing_sub": sub,
            "billing_grace": grace_flag == "grace",
            "nav": nav,
            "today_iso": local_today_iso(),
            "demo_mode": is_demo_request(),
            "demo_reset_hours": demo_reset_hours(),
            "other_demo_url": homestead_demo_url(),
            **extra,
        },
    )


def _set_session_cookies(resp: RedirectResponse, user_id: int, merchant_id: int | None = None):
    token = create_user_session(user_id, days_valid=SESSION_DAYS)
    secure = os.environ.get("INVENTORY_COOKIE_SECURE", "0") == "1"
    resp.set_cookie(
        COOKIE, token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=secure
    )
    if merchant_id is not None:
        resp.set_cookie(
            MERCHANT_COOKIE,
            str(merchant_id),
            max_age=SESSION_DAYS * 86400,
            httponly=True,
            samesite="lax",
            secure=secure,
        )


def _sales_query(
    period: str,
    date_from: str,
    date_to: str,
    market_date: str = "",
    tz: ZoneInfo | None = None,
) -> dict:
    target_tz = tz or local_tz()
    rng = resolve_range(period, date_from, date_to, market_date, tz=target_tz)
    rng["since"], rng["until"] = utc_bounds(rng["start"], rng["end"], tz=target_tz)
    return rng


def _parse_dollars_to_cents(raw: str | None) -> int | None:
    text = (raw or "").strip().replace("$", "").replace(",", "")
    if not text:
        return None
    return max(0, round(float(text) * 100))


def _resolve_marketplace_windows(
    merchant_id: int, marketplace: str, rng: dict
) -> tuple[int | None, list[tuple[str, str]] | None]:
    mp_id = int(marketplace) if (marketplace or "").strip().isdigit() else None
    if not mp_id:
        return None, None
    return mp_id, marketplace_utc_windows(
        merchant_id, mp_id, rng["date_from"], rng["date_to"], local_tz()
    )


def _csv_safe(value) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text
