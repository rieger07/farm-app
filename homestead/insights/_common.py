"""Shared date, formatting, slug, and chart palette helpers for insights."""

from __future__ import annotations

from datetime import date
import re

SERIES_PALETTE: tuple[str, ...] = (
    "#2d5a43",  # Forest green
    "#b45309",  # Warm amber
    "#1d4ed8",  # Cobalt blue
    "#7e22ce",  # Plum
    "#b91c1c",  # Rust red
    "#0f766e",  # Teal
    "#65a30d",  # Olive
    "#7c2d12",  # Saddle brown
)


def year_of(dt_str: str | None) -> int | None:
    s = str(dt_str or "").strip()
    if len(s) >= 4 and s[:4].isdigit():
        return int(s[:4])
    return None


def fmt_month_label(ym: str) -> str:
    if len(ym) != 7 or ym[4] != "-":
        return ym
    try:
        dt = date.fromisoformat(f"{ym}-01")
        return dt.strftime("%b '%y")
    except ValueError:
        return ym


def safe_iso_date(raw: str | None) -> date | None:
    s = str(raw or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def slug_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(raw or "").strip().lower()).strip("-") or "item"
