"""Shared IANA timezone validation, request-scoped ContextVar propagation, and UTC conversion."""

from __future__ import annotations

from contextvars import ContextVar, Token
from datetime import date, datetime, timezone
import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_TIMEZONE = "America/New_York"

COMMON_TIMEZONE_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "US & Canada",
        (
            ("America/New_York", "Eastern Time — New York, NJ, PA, FL"),
            ("America/Chicago", "Central Time — Chicago, TX, WI, MN"),
            ("America/Denver", "Mountain Time — Denver, CO, UT, MT"),
            ("America/Phoenix", "Mountain Time — Arizona (no DST)"),
            ("America/Los_Angeles", "Pacific Time — Los Angeles, WA, OR"),
            ("America/Anchorage", "Alaska Time"),
            ("Pacific/Honolulu", "Hawaii Time (no DST)"),
            ("America/Puerto_Rico", "Atlantic Time — Puerto Rico"),
            ("America/Halifax", "Atlantic Time — Canada"),
            ("America/St_Johns", "Newfoundland Time"),
        ),
    ),
    (
        "International & UTC",
        (
            ("UTC", "Coordinated Universal Time (UTC)"),
            ("Europe/London", "London (GMT / BST)"),
            ("Europe/Dublin", "Dublin (GMT / IST)"),
            ("Europe/Paris", "Paris (CET / CEST)"),
            ("Europe/Berlin", "Berlin (CET / CEST)"),
            ("Australia/Sydney", "Sydney (AEST / AEDT)"),
            ("Australia/Melbourne", "Melbourne (AEST / AEDT)"),
            ("Australia/Brisbane", "Brisbane (AEST)"),
            ("Australia/Perth", "Perth (AWST)"),
            ("Pacific/Auckland", "Auckland (NZST / NZDT)"),
        ),
    ),
)

_REQUEST_TZ: ContextVar[ZoneInfo | None] = ContextVar("farm_request_tz", default=None)


def default_timezone_name() -> str:
    """Return the validated default IANA timezone name from env or fallback."""
    for key in ("APP_TZ", "INVENTORY_TZ"):
        raw = (os.environ.get(key) or "").strip()
        if raw:
            try:
                return normalize_timezone(raw)
            except ValueError:
                continue
    return DEFAULT_TIMEZONE


def normalize_timezone(raw: str | None) -> str:
    """Validate and normalize an IANA timezone string or raise ValueError."""
    clean = str(raw or "").strip()
    if (
        not clean
        or len(clean) > 64
        or clean.startswith("/")
        or ".." in clean
        or "\\" in clean
    ):
        raise ValueError("Invalid timezone.")
    try:
        ZoneInfo(clean)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"Unknown timezone: {clean}") from exc
    return clean


def safe_timezone_name(raw: str | None) -> str:
    """Return a valid IANA timezone name, falling back to default_timezone_name()."""
    try:
        return normalize_timezone(raw)
    except ValueError:
        return default_timezone_name()


def has_request_tz() -> bool:
    """Return True if a request-scoped timezone is currently active."""
    return _REQUEST_TZ.get() is not None


def set_request_tz(tz: ZoneInfo | str | None) -> Token[ZoneInfo | None]:
    """Bind the active request's ZoneInfo to the current async context."""
    zone = tz if isinstance(tz, ZoneInfo) else ZoneInfo(safe_timezone_name(tz))
    return _REQUEST_TZ.set(zone)


def reset_request_tz(token: Token[ZoneInfo | None]) -> None:
    """Restore the previous request-scoped timezone token."""
    _REQUEST_TZ.reset(token)


def resolve_tz(tz: ZoneInfo | str | None = None) -> ZoneInfo:
    """Resolve an explicit ZoneInfo/name, active request ContextVar, or default TZ."""
    if isinstance(tz, ZoneInfo):
        return tz
    if isinstance(tz, str) and tz.strip():
        return ZoneInfo(safe_timezone_name(tz))
    req_tz = _REQUEST_TZ.get()
    if req_tz is not None:
        return req_tz
    return ZoneInfo(default_timezone_name())


active_tz = resolve_tz


def local_now(tz: ZoneInfo | str | None = None) -> datetime:
    """Return the current timezone-aware datetime in the active/resolved timezone."""
    return datetime.now(active_tz(tz))


def local_today(tz: ZoneInfo | str | None = None) -> date:
    """Return today's local calendar date in the active/resolved timezone."""
    return local_now(tz).date()


def local_today_iso(tz: ZoneInfo | str | None = None) -> str:
    """Return today's YYYY-MM-DD date string in the active/resolved timezone."""
    return local_today(tz).isoformat()


def local_date_to_utc_iso(d: date, tz: ZoneInfo | str | None = None) -> str:
    """Convert midnight on local date ``d`` to a naive UTC ISO seconds string."""
    local_dt = datetime(d.year, d.month, d.day, tzinfo=active_tz(tz))
    return local_dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def utc_to_local(iso_ts: str, tz: ZoneInfo | str | None = None) -> datetime:
    """Parse a naive-UTC or offset-aware ISO timestamp into the target timezone."""
    clean = str(iso_ts or "").strip()
    if clean.endswith("Z"):
        clean = clean[:-1] + "+00:00"
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(active_tz(tz))


def local_date_str(raw: str | None, tz: ZoneInfo | str | None = None) -> str:
    """Convert a UTC ISO timestamp to local YYYY-MM-DD, preserving bare YYYY-MM-DD dates."""
    clean = str(raw or "").strip()
    if not clean:
        return ""
    if len(clean) == 10:
        try:
            date.fromisoformat(clean)
            return clean
        except ValueError:
            pass
    try:
        return utc_to_local(clean, tz).date().isoformat()
    except ValueError:
        return clean[:10]


def format_local_ts(
    iso_ts: str | None,
    tz: ZoneInfo | str | None = None,
    *,
    include_year: bool | None = None,
) -> str:
    """Format a UTC ISO timestamp in local time (e.g. 'Jul 1 · 9:30 pm')."""
    clean = str(iso_ts or "").strip()
    if not clean:
        return ""
    if len(clean) == 10:
        try:
            date.fromisoformat(clean)
            return clean
        except ValueError:
            pass
    try:
        local_dt = utc_to_local(clean, tz)
        show_yr = (
            include_year
            if include_year is not None
            else (local_dt.year != local_today(tz).year)
        )
        fmt = "%b %-d, %Y · %-I:%M %p" if show_yr else "%b %-d · %-I:%M %p"
        return local_dt.strftime(fmt).replace("AM", "am").replace("PM", "pm")
    except ValueError:
        if len(clean) >= 16:
            return f"{clean[:10]} {clean[11:16]}"
        return clean


def timezone_preview(tz_name: str | None) -> dict[str, str]:
    """Return display metadata and current local clock preview for an IANA timezone."""
    clean = safe_timezone_name(tz_name)
    now = datetime.now(ZoneInfo(clean))
    off = now.utcoffset()
    if off is None or off.total_seconds() == 0:
        offset_str = "UTC"
    else:
        total_secs = int(off.total_seconds())
        sign = "+" if total_secs >= 0 else "-"
        hrs, mins = divmod(abs(total_secs) // 60, 60)
        offset_str = f"UTC{sign}{hrs}" if mins == 0 else f"UTC{sign}{hrs}:{mins:02d}"
    return {
        "name": clean,
        "abbr": now.strftime("%Z"),
        "offset": offset_str,
        "now_display": now.strftime("%a %b %-d, %-I:%M %p %Z"),
    }


def timezone_groups_for_select(
    current_tz: str | None = None,
) -> list[tuple[str, list[tuple[str, str]]]]:
    """Build grouped timezone options for <select>, prepending any custom valid zone."""
    groups: list[tuple[str, list[tuple[str, str]]]] = [
        (grp_label, list(items)) for grp_label, items in COMMON_TIMEZONE_GROUPS
    ]
    known = {code for _, items in groups for code, _ in items}
    if current_tz:
        try:
            clean = normalize_timezone(current_tz)
        except ValueError:
            clean = ""
        if clean and clean not in known:
            groups.insert(0, ("Current Workspace", [(clean, f"{clean} (Current)")]))
    return groups
