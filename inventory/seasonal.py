"""All-time seasonal & monthly product performance analytics for Iron Ledger."""

from __future__ import annotations

from datetime import date, datetime, timezone

from inventory.db import get_connection
from inventory.stock import fmt_qty
from shared.bridge import list_homestead_paid_transactions
from shared.tz import local_today

SEASONS: tuple[tuple[str, str, str, tuple[int, int, int]], ...] = (
    ("spring", "Spring", "Mar–May", (3, 4, 5)),
    ("summer", "Summer", "Jun–Aug", (6, 7, 8)),
    ("fall", "Fall", "Sep–Nov", (9, 10, 11)),
    ("winter", "Winter", "Dec–Feb", (12, 1, 2)),
)
SEASON_META: dict[str, dict] = {
    key: {"key": key, "label": label, "months_label": m_lbl, "months": months}
    for key, label, m_lbl, months in SEASONS
}
_MONTH_TO_SEASON: dict[int, str] = {
    m: key for key, _, _, months in SEASONS for m in months
}
MONTH_LABELS: tuple[str, ...] = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def season_for_month(month: int) -> str:
    """Return the meteorological season key for a month number ``1..12``."""
    return _MONTH_TO_SEASON.get(int(month), "winter")


def current_and_next_season(today: date | None = None) -> tuple[dict, dict]:
    """Return ``(current_season_meta, next_season_meta)`` for ``today``."""
    ref = today or local_today()
    cur_key = season_for_month(ref.month)
    order = [s[0] for s in SEASONS]
    idx = order.index(cur_key)
    nxt_key = order[(idx + 1) % len(order)]
    return SEASON_META[cur_key], SEASON_META[nxt_key]


def _local_date(ts_raw: str, tz) -> date:
    clean = str(ts_raw or "").replace("Z", "")[:19]
    dt = datetime.fromisoformat(clean)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(tz).date()


def _heat_level(val: float, max_val: float) -> int:
    if val <= 0 or max_val <= 0:
        return 0
    ratio = val / max_val
    if ratio >= 0.85:
        return 4
    if ratio >= 0.60:
        return 3
    if ratio >= 0.35:
        return 2
    return 1


def _fmt_rate_short(val: float, metric: str) -> str:
    if metric == "units":
        return f"{val:.1f}/d"
    dollars = val / 100.0
    if dollars >= 100:
        return f"${dollars:,.0f}/d"
    return f"${dollars:,.2f}/d"


def seasonal_product_performance(
    merchant_id: int,
    tz,
    *,
    marketplace_id: int | None = None,
    source: str = "all",
    group_by: str = "item",
    metric: str = "revenue",
    today: date | None = None,
) -> dict:
    """Compare normalized product velocity (per active sale day) across seasons & months."""
    mid = int(merchant_id)
    src = source if source in ("all", "pos", "homestead") else "all"
    grp_mode = group_by if group_by in ("item", "category") else "item"
    met = metric if metric in ("revenue", "units") else "revenue"
    ref_today = today or (datetime.now(tz).date() if tz is not None else local_today())
    cur_season, nxt_season = current_and_next_season(ref_today)

    conn = get_connection()
    try:
        allowed_dates: set[str] | None = None
        if marketplace_id is not None:
            md_rows = conn.execute(
                "SELECT DISTINCT market_date FROM market_days WHERE merchant_id = ? AND marketplace_id = ?",
                (mid, int(marketplace_id)),
            ).fetchall()
            allowed_dates = {str(r["market_date"]) for r in md_rows}

        pos_rows = []
        if src in ("all", "pos"):
            pos_rows = conn.execute(
                """
                SELECT si.sku_id,
                       si.name_snapshot,
                       si.quantity,
                       si.unit_price_cents,
                       s.occurred_at,
                       COALESCE(k.name, '') AS sku_name,
                       COALESCE(k.variant_name, '') AS variant_name,
                       COALESCE(k.category, '') AS sku_category,
                       COALESCE(k.sell_mode, 'unit') AS sell_mode,
                       COALESCE(k.item_type, 'product') AS item_type
                FROM sale_items si
                JOIN sales s ON s.id = si.sale_id
                LEFT JOIN skus k ON k.id = si.sku_id
                WHERE s.merchant_id = ? AND s.status = 'completed'
                  AND COALESCE(k.item_type, 'product') != 'fee'
                ORDER BY s.occurred_at ASC, si.id ASC
                """,
                (mid,),
            ).fetchall()
    finally:
        conn.close()

    # Unified observations: (local_d, row_key, label, source_tag, category_label, units_qty, rev_cents)
    observations: list[tuple[date, str, str, str, str, float, int]] = []

    for r in pos_rows:
        try:
            local_d = _local_date(r["occurred_at"], tz)
        except ValueError:
            continue
        d_str = local_d.isoformat()
        if allowed_dates is not None and d_str not in allowed_dates:
            continue

        qty_raw = float(r["quantity"] or 0.0)
        units_qty = 1.0 if (r["sell_mode"] or "unit") == "lb_stock_unit" else qty_raw
        rev_cents = max(0, round(qty_raw * int(r["unit_price_cents"] or 0)))
        if units_qty <= 0 and rev_cents <= 0:
            continue

        cat_lbl = str(r["sku_category"] or "").strip() or "Uncategorized"
        if r["sku_id"] is not None and str(r["sku_name"] or "").strip():
            vname = str(r["variant_name"] or "").strip()
            item_lbl = f"{r['sku_name']} · {vname}" if vname else str(r["sku_name"])
            item_key = f"pos:sku:{int(r['sku_id'])}"
        else:
            item_lbl = str(r["name_snapshot"] or "Item").strip()
            item_key = f"pos:name:{item_lbl.lower()}"

        if grp_mode == "category":
            row_key = f"cat:{cat_lbl.lower()}"
            row_label = cat_lbl
        else:
            row_key = item_key
            row_label = item_lbl
        observations.append((local_d, row_key, row_label, "pos", cat_lbl, units_qty, rev_cents))

    if src in ("all", "homestead"):
        hs_txns = list_homestead_paid_transactions(mid, tz=tz)
        for tx in hs_txns:
            d_str = str(tx.get("date_str") or "")
            if not d_str:
                continue
            if allowed_dates is not None and d_str not in allowed_dates:
                continue
            try:
                local_d = date.fromisoformat(d_str)
            except ValueError:
                continue
            sp_lbl = str(tx.get("species_label") or "Livestock").strip()
            units_qty = max(0.0, float(tx.get("units") or 1))
            rev_cents = max(0, int(tx.get("total_cents") or 0))
            if units_qty <= 0 and rev_cents <= 0:
                continue
            if grp_mode == "category":
                row_key = "cat:homestead pickups & live"
                row_label = "Homestead Pickups & Live"
            else:
                row_key = f"hs:{sp_lbl.lower()}"
                row_label = f"Homestead · {sp_lbl}"
            observations.append(
                (local_d, row_key, row_label, "homestead", "Homestead", units_qty, rev_cents)
            )

    if not observations:
        return {
            "has_data": False,
            "date_min": "",
            "date_max": "",
            "observed_seasons_count": 0,
            "observed_seasons": [],
            "seasons_meta": [
                {**SEASON_META[s_k], "active_days": 0, "total_rev_cents": 0}
                for s_k, _, _, _ in SEASONS
            ],
            "month_labels": MONTH_LABELS,
            "current_season": cur_season,
            "next_season": nxt_season,
            "current_spotlight": [],
            "next_spotlight": [],
            "rows": [],
            "source": src,
            "group_by": grp_mode,
            "metric": met,
        }

    # Global active sale days per season & month (fair velocity denominators)
    season_dates: dict[str, set[date]] = {s_k: set() for s_k, _, _, _ in SEASONS}
    month_dates: dict[int, set[date]] = {m: set() for m in range(1, 13)}
    season_total_rev: dict[str, int] = {s_k: 0 for s_k, _, _, _ in SEASONS}

    all_dates: list[date] = []
    agg: dict[str, dict] = {}

    for local_d, row_key, row_label, src_tag, cat_lbl, u_qty, rev_c in observations:
        all_dates.append(local_d)
        s_k = season_for_month(local_d.month)
        m_num = local_d.month
        season_dates[s_k].add(local_d)
        month_dates[m_num].add(local_d)
        season_total_rev[s_k] += rev_c

        entry = agg.get(row_key)
        if entry is None:
            entry = {
                "key": row_key,
                "label": row_label,
                "source_tag": src_tag,
                "category_label": cat_lbl,
                "total_rev_cents": 0,
                "total_units": 0.0,
                "lines_count": 0,
                "season_rev": {sk: 0 for sk, _, _, _ in SEASONS},
                "season_units": {sk: 0.0 for sk, _, _, _ in SEASONS},
                "month_rev": {m: 0 for m in range(1, 13)},
                "month_units": {m: 0.0 for m in range(1, 13)},
            }
            agg[row_key] = entry
        entry["total_rev_cents"] += rev_c
        entry["total_units"] += u_qty
        entry["lines_count"] += 1
        entry["season_rev"][s_k] += rev_c
        entry["season_units"][s_k] += u_qty
        entry["month_rev"][m_num] += rev_c
        entry["month_units"][m_num] += u_qty

    season_days = {sk: len(ds) for sk, ds in season_dates.items()}
    month_days = {m: len(ds) for m, ds in month_dates.items()}
    observed_seasons = [sk for sk, _, _, _ in SEASONS if season_days[sk] > 0]
    obs_count = len(observed_seasons)

    seasons_meta = [
        {
            **SEASON_META[sk],
            "active_days": season_days[sk],
            "total_rev_cents": season_total_rev[sk],
        }
        for sk, _, _, _ in SEASONS
    ]

    rows: list[dict] = []
    for entry in agg.values():
        # Per-season rates & shares
        s_cells: dict[str, dict] = {}
        s_rate_vals: dict[str, float] = {}
        for sk, _, _, _ in SEASONS:
            d_cnt = season_days[sk]
            r_c = entry["season_rev"][sk]
            u_q = entry["season_units"][sk]
            rev_per_day = round(r_c / d_cnt) if d_cnt > 0 else None
            units_per_day = round(u_q / d_cnt, 2) if d_cnt > 0 else None
            rate_val = (
                float(rev_per_day or 0) if met == "revenue" else float(units_per_day or 0.0)
            )
            s_rate_vals[sk] = rate_val
            share_pct = (
                round((r_c / season_total_rev[sk]) * 100.0, 1)
                if season_total_rev[sk] > 0
                else 0.0
            )
            s_cells[sk] = {
                "rev_cents": r_c,
                "units": fmt_qty(u_q),
                "days": d_cnt,
                "rev_per_day_cents": rev_per_day,
                "units_per_day": units_per_day,
                "rate_display": _fmt_rate_short(rate_val, met) if d_cnt > 0 and rate_val > 0 else "—",
                "share_pct": share_pct,
                "heat": 0,
                "is_peak": False,
            }

        max_s_rate = max((s_rate_vals[sk] for sk in observed_seasons), default=0.0)
        peak_season = None
        if observed_seasons and max_s_rate > 0:
            peak_season = max(
                observed_seasons,
                key=lambda sk: (s_rate_vals[sk], entry["season_rev"][sk]),
            )
        avg_s_rate = (
            sum(s_rate_vals[sk] for sk in observed_seasons) / obs_count
            if obs_count > 0
            else 0.0
        )
        lift = (
            round(max_s_rate / avg_s_rate, 1)
            if (obs_count >= 2 and avg_s_rate > 0 and max_s_rate > 0)
            else None
        )

        for sk in observed_seasons:
            s_cells[sk]["heat"] = _heat_level(s_rate_vals[sk], max_s_rate)
            s_cells[sk]["is_peak"] = bool(sk == peak_season and s_rate_vals[sk] > 0)

        if obs_count < 2:
            badge_kind, badge_text, badge_tone = "baseline", "Building baseline", "gray"
        elif entry["lines_count"] < 2 and entry["total_rev_cents"] < 2000:
            badge_kind, badge_text, badge_tone = "low_sample", "Low sample", "gray"
        elif lift is not None and lift >= 1.45 and peak_season is not None:
            badge_kind = "peak"
            badge_text = f"{SEASON_META[peak_season]['label']} Peak · {lift:.1f}×"
            if peak_season == cur_season["key"]:
                badge_tone = "green"
            elif peak_season == nxt_season["key"]:
                badge_tone = "amber"
            else:
                badge_tone = "blue"
        else:
            badge_kind, badge_text, badge_tone = "staple", "Year-round staple", "gray"

        # 12-Month cells
        m_rate_vals: dict[int, float] = {}
        for m in range(1, 13):
            md_cnt = month_days[m]
            r_c = entry["month_rev"][m]
            u_q = entry["month_units"][m]
            m_rate_vals[m] = (r_c / md_cnt) if (md_cnt > 0 and met == "revenue") else ((u_q / md_cnt) if md_cnt > 0 else 0.0)
        max_m_rate = max(m_rate_vals.values(), default=0.0)
        peak_month = (
            max(range(1, 13), key=lambda m: (m_rate_vals[m], entry["month_rev"][m]))
            if max_m_rate > 0
            else None
        )
        month_cells: list[dict] = []
        for m in range(1, 13):
            md_cnt = month_days[m]
            r_val = m_rate_vals[m]
            month_cells.append(
                {
                    "month": m,
                    "label": MONTH_LABELS[m - 1],
                    "rev_cents": entry["month_rev"][m],
                    "units": fmt_qty(entry["month_units"][m]),
                    "days": md_cnt,
                    "rate_display": _fmt_rate_short(r_val, met) if md_cnt > 0 and r_val > 0 else "—",
                    "heat": _heat_level(r_val, max_m_rate),
                    "is_peak": bool(m == peak_month and r_val > 0),
                }
            )
        top_months = sorted(
            [mc for mc in month_cells if mc["rev_cents"] > 0 or mc["units"] > 0],
            key=lambda mc: (-m_rate_vals[mc["month"]], -mc["rev_cents"]),
        )[:4]

        rows.append(
            {
                "key": entry["key"],
                "label": entry["label"],
                "source_tag": entry["source_tag"],
                "category_label": entry["category_label"],
                "total_rev_cents": entry["total_rev_cents"],
                "total_units": fmt_qty(entry["total_units"]),
                "lines_count": entry["lines_count"],
                "seasons": s_cells,
                "months": month_cells,
                "top_months": top_months,
                "peak_season": peak_season,
                "peak_season_label": SEASON_META[peak_season]["label"] if peak_season else "—",
                "peak_month": peak_month,
                "peak_month_label": MONTH_LABELS[peak_month - 1] if peak_month else "—",
                "lift": lift,
                "badge_kind": badge_kind,
                "badge_text": badge_text,
                "badge_tone": badge_tone,
            }
        )

    rows.sort(key=lambda r: (-r["total_rev_cents"], -float(r["total_units"]), r["label"].lower()))
    display_rows = rows[:30]

    def _spotlight_for(season_key: str) -> list[dict]:
        cands = [
            r
            for r in rows
            if r["seasons"][season_key]["rev_cents"] > 0 or float(r["seasons"][season_key]["units"] or 0) > 0
        ]
        cands.sort(
            key=lambda r: (
                0 if (r["badge_kind"] == "peak" and r["peak_season"] == season_key) else 1,
                -(r["seasons"][season_key]["rev_per_day_cents"] or 0)
                if met == "revenue"
                else -(r["seasons"][season_key]["units_per_day"] or 0.0),
                -r["seasons"][season_key]["rev_cents"],
            )
        )
        out_spot: list[dict] = []
        for r in cands[:4]:
            cell = r["seasons"][season_key]
            out_spot.append(
                {
                    "label": r["label"],
                    "source_tag": r["source_tag"],
                    "rate_display": cell["rate_display"],
                    "share_pct": cell["share_pct"],
                    "rev_cents": cell["rev_cents"],
                    "units": cell["units"],
                    "badge_text": r["badge_text"],
                    "badge_tone": r["badge_tone"],
                }
            )
        return out_spot

    return {
        "has_data": True,
        "date_min": min(all_dates).isoformat(),
        "date_max": max(all_dates).isoformat(),
        "observed_seasons_count": obs_count,
        "observed_seasons": observed_seasons,
        "seasons_meta": seasons_meta,
        "month_labels": MONTH_LABELS,
        "current_season": cur_season,
        "next_season": nxt_season,
        "current_spotlight": _spotlight_for(cur_season["key"]),
        "next_spotlight": _spotlight_for(nxt_season["key"]),
        "rows": display_rows,
        "total_items": len(rows),
        "source": src,
        "group_by": grp_mode,
        "metric": met,
    }
