"""Feed price intelligence: species-specific $/lb over time, vendor matrices, outliers, and presets."""

from __future__ import annotations

from datetime import timedelta
import statistics

from homestead.config import DEFAULT_BAG_WEIGHT, format_species_display
from homestead.db.core import get_db_connection, get_species_catalog
from homestead.db.eggs import (
    feed_tags_label,
    get_layer_settings,
    normalize_feed_species_tags,
)
from homestead.db.herds import herd_species_label, normalize_herd_species
from homestead.insights._common import (
    SERIES_PALETTE,
    fmt_month_label,
    slug_key,
    year_of,
)
from shared.tz import local_today


def _classify_batch_feed(feed_type: str | None) -> str:
    ft = str(feed_type or "").strip().lower()
    return "Starter" if ft == "starter" else "Grower"


def _classify_layer_feed(feed_type: str | None) -> str:
    ft = str(feed_type or "").strip().lower()
    if ft == "scratch":
        return "Scratch"
    if ft == "supplement":
        return "Supplement"
    return "Layer"


def _classify_herd_feed(feed_category: str | None) -> str:
    fc = str(feed_category or "").strip().lower()
    if fc == "hay":
        return "Hay"
    if fc == "supplement":
        return "Supplement"
    return "Herd Grain"


def collect_all_feed_records(user_id: int, bag_weight: int) -> list[dict]:
    """Load positive-cost feed & hay purchase lines across batches, layers, herds, and expenses."""
    uid = int(user_id)
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    records: list[dict] = []

    with get_db_connection() as conn:
        b_rows = conn.execute(
            """
            SELECT fl.id, fl.batch_id, fl.feed_date, fl.feed_type, fl.bags,
                   fl.feed_lbs, fl.cost_total, COALESCE(fl.delivery_fee, 0.0) AS delivery_fee,
                   fl.vendor, b.name AS batch_name,
                   b.species AS batch_species
            FROM batch_feed_logs fl
            JOIN batches b ON b.id = fl.batch_id
            WHERE b.user_id = ? AND fl.cost_total > 0
            """,
            (uid,),
        ).fetchall()

        l_rows = conn.execute(
            """
            SELECT id, feed_date, feed_type, species_tags, bags, feed_lbs, cost_total,
                   COALESCE(delivery_fee, 0.0) AS delivery_fee, vendor
            FROM layer_feed_logs
            WHERE user_id = ? AND cost_total > 0
            """,
            (uid,),
        ).fetchall()

        h_rows = conn.execute(
            """
            SELECT fl.id, fl.herd_id, fl.feed_date, fl.feed_category, fl.quantity,
                   fl.unit, fl.weight_lbs, fl.cost_total,
                   COALESCE(fl.delivery_fee, 0.0) AS delivery_fee, fl.vendor,
                   h.name AS herd_name, h.species AS herd_species
            FROM herd_feed_logs fl
            JOIN herds h ON h.id = fl.herd_id
            WHERE fl.user_id = ? AND fl.cost_total > 0
            """,
            (uid,),
        ).fetchall()

        fe_rows = conn.execute(
            """
            SELECT fe.id, fe.batch_id, fe.expense_date, fe.vendor, fe.amount,
                   COALESCE(fe.delivery_fee, 0.0) AS delivery_fee,
                   b.name AS batch_name, b.species AS batch_species
            FROM farm_expenses fe
            LEFT JOIN batches b ON b.id = fe.batch_id
            WHERE fe.user_id = ? AND fe.category = 'Feed' AND fe.amount > 0
            """,
            (uid,),
        ).fetchall()

    for r in b_rows:
        cost = round(float(r["cost_total"] or 0.0), 2)
        dfee = round(float(r["delivery_fee"] or 0.0), 2)
        base_cost = round(max(0.0, cost - dfee), 2)
        bags = float(r["bags"] or 0.0)
        lbs = float(r["feed_lbs"] or 0.0)
        if lbs <= 0 and bags > 0:
            lbs = bags * safe_bw
        fg = _classify_batch_feed(r["feed_type"])
        sp_disp = format_species_display(r["batch_species"] or "")
        cost_per_lb = (cost / lbs) if lbs > 0 else None
        records.append(
            {
                "source": "batch",
                "preset_kind": fg.lower(),
                "species_key": sp_disp.lower(),
                "species_display": sp_disp,
                "feed_group": fg,
                "feed_subtype": f"{sp_disp} · {fg}",
                "date": str(r["feed_date"] or "")[:10],
                "vendor": str(r["vendor"] or "").strip(),
                "allocation": str(r["batch_name"] or f"Batch #{r['batch_id']}"),
                "weight_lbs": round(lbs, 2),
                "bags": round(bags, 2),
                "bales": 0.0,
                "cost_total": cost,
                "delivery_fee": dfee,
                "base_cost_total": base_cost,
                "cost_per_lb": round(cost_per_lb, 4) if cost_per_lb is not None else None,
                "bag_equiv_price": (
                    round(cost_per_lb * safe_bw, 2)
                    if cost_per_lb is not None
                    else (round(cost / bags, 2) if bags > 0 else None)
                ),
                "cost_per_bale": None,
                "source_url": f"/batches/{int(r['batch_id'])}",
            }
        )

    for r in l_rows:
        cost = round(float(r["cost_total"] or 0.0), 2)
        dfee = round(float(r["delivery_fee"] or 0.0), 2)
        base_cost = round(max(0.0, cost - dfee), 2)
        bags = float(r["bags"] or 0.0)
        lbs = float(r["feed_lbs"] or 0.0)
        if lbs <= 0 and bags > 0:
            lbs = bags * safe_bw
        fg = _classify_layer_feed(r["feed_type"])
        norm_tags = normalize_feed_species_tags(r["species_tags"])
        tag_lbl = "Layers" if norm_tags == "all" else feed_tags_label(norm_tags)
        cost_per_lb = (cost / lbs) if lbs > 0 else None
        records.append(
            {
                "source": "layer",
                "preset_kind": fg.lower() if fg in ("Layer", "Scratch") else "",
                "species_key": "",
                "species_display": tag_lbl,
                "feed_group": fg,
                "feed_subtype": f"{tag_lbl} · {fg}",
                "date": str(r["feed_date"] or "")[:10],
                "vendor": str(r["vendor"] or "").strip(),
                "allocation": f"Laying Flock ({tag_lbl})",
                "weight_lbs": round(lbs, 2),
                "bags": round(bags, 2),
                "bales": 0.0,
                "cost_total": cost,
                "delivery_fee": dfee,
                "base_cost_total": base_cost,
                "cost_per_lb": round(cost_per_lb, 4) if cost_per_lb is not None else None,
                "bag_equiv_price": (
                    round(cost_per_lb * safe_bw, 2)
                    if cost_per_lb is not None
                    else (round(cost / bags, 2) if bags > 0 else None)
                ),
                "cost_per_bale": None,
                "source_url": "/eggs?tab=flock",
            }
        )

    for r in h_rows:
        cost = round(float(r["cost_total"] or 0.0), 2)
        dfee = round(float(r["delivery_fee"] or 0.0), 2)
        base_cost = round(max(0.0, cost - dfee), 2)
        qty = float(r["quantity"] or 0.0)
        unit = str(r["unit"] or "bags").strip().lower()
        fg = _classify_herd_feed(r["feed_category"])
        h_sp = herd_species_label(normalize_herd_species(r["herd_species"]))
        lbs = float(r["weight_lbs"] or 0.0)
        if lbs <= 0 and unit == "bags" and qty > 0:
            lbs = qty * safe_bw
        elif lbs <= 0 and unit == "lbs" and qty > 0:
            lbs = qty
        bales = qty if (fg == "Hay" and unit == "bales" and qty > 0) else 0.0
        bags = qty if unit == "bags" and qty > 0 else 0.0
        cost_per_lb = (cost / lbs) if lbs > 0 else None
        cost_per_bale = (cost / bales) if bales > 0 else None
        records.append(
            {
                "source": "herd",
                "preset_kind": "",
                "species_key": "",
                "species_display": h_sp,
                "feed_group": fg,
                "feed_subtype": f"{h_sp} · {fg}",
                "date": str(r["feed_date"] or "")[:10],
                "vendor": str(r["vendor"] or "").strip(),
                "allocation": str(r["herd_name"] or f"Herd #{r['herd_id']}"),
                "weight_lbs": round(lbs, 2),
                "bags": round(bags, 2),
                "bales": round(bales, 2),
                "cost_total": cost,
                "delivery_fee": dfee,
                "base_cost_total": base_cost,
                "cost_per_lb": round(cost_per_lb, 4) if cost_per_lb is not None else None,
                "bag_equiv_price": (
                    round(cost_per_lb * safe_bw, 2)
                    if (cost_per_lb is not None and fg != "Hay")
                    else (round(cost / bags, 2) if bags > 0 else None)
                ),
                "cost_per_bale": round(cost_per_bale, 2) if cost_per_bale is not None else None,
                "source_url": f"/herds?herd_id={int(r['herd_id'])}",
            }
        )

    for r in fe_rows:
        bid = r["batch_id"]
        sp_disp = format_species_display(r["batch_species"] or "") if bid else ""
        subtype = f"{sp_disp} · Feed Receipt" if sp_disp else "General Feed Receipt"
        cost = round(float(r["amount"] or 0.0), 2)
        dfee = round(float(r["delivery_fee"] or 0.0), 2)
        base_cost = round(max(0.0, cost - dfee), 2)
        records.append(
            {
                "source": "batch_expense" if bid else "general_expense",
                "preset_kind": "",
                "species_key": sp_disp.lower() if sp_disp else "",
                "species_display": sp_disp or "General",
                "feed_group": "Other Feed",
                "feed_subtype": subtype,
                "date": str(r["expense_date"] or "")[:10],
                "vendor": str(r["vendor"] or "").strip(),
                "allocation": str(r["batch_name"] or f"Batch #{bid}") if bid else "General Feed",
                "weight_lbs": 0.0,
                "bags": 0.0,
                "bales": 0.0,
                "cost_total": cost,
                "delivery_fee": dfee,
                "base_cost_total": base_cost,
                "cost_per_lb": None,
                "bag_equiv_price": None,
                "cost_per_bale": None,
                "source_url": f"/batches/{int(bid)}" if bid else "/financials?tab=taxes",
            }
        )

    records.sort(key=lambda x: x["date"])
    return records


def build_feed_chart(series: list[dict], *, stroke_color: str = "var(--green)") -> dict | None:
    """Build pure SVG coordinate payload for monthly weighted $/lb trend."""
    pts_data = [m for m in series if m.get("avg_per_lb") is not None]
    if len(pts_data) < 2:
        return None
    w, h = 600.0, 170.0
    pad_l, pad_r, pad_t, pad_b = 54.0, 22.0, 18.0, 30.0
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    vals = [float(m["avg_per_lb"]) for m in pts_data]
    v_min = min(vals)
    v_max = max(vals)
    if v_max - v_min < 0.02:
        y_min = max(0.0, round(v_min - 0.05, 2))
        y_max = round(v_max + 0.05, 2)
    else:
        margin = (v_max - v_min) * 0.15
        y_min = max(0.0, round(v_min - margin, 2))
        y_max = round(v_max + margin, 2)
    y_span = max(0.01, y_max - y_min)

    dots: list[dict] = []
    poly_pts: list[str] = []
    n = len(pts_data)
    for idx, m in enumerate(pts_data):
        x = pad_l + (plot_w * idx / (n - 1))
        val = float(m["avg_per_lb"])
        y = pad_t + plot_h * (1.0 - ((val - y_min) / y_span))
        poly_pts.append(f"{x:.1f},{y:.1f}")
        dots.append(
            {
                "x": round(x, 1),
                "y": round(y, 1),
                "label": m["label"],
                "val_str": f"${val:.3f}/lb",
                "bag_str": (
                    f"${float(m['avg_bag_equiv']):.2f}/bag"
                    if m.get("avg_bag_equiv") is not None
                    else (
                        f"${float(m['hay_avg_bale']):.2f}/bale"
                        if m.get("hay_avg_bale") is not None
                        else ""
                    )
                ),
            }
        )
    return {
        "width": int(w),
        "height": int(h),
        "stroke": stroke_color,
        "points": " ".join(poly_pts),
        "dots": dots,
        "y_min": y_min,
        "y_mid": round((y_min + y_max) / 2.0, 2),
        "y_max": y_max,
    }


def build_multi_series_feed_chart(type_rows: list[dict], *, max_lines: int = 6) -> dict | None:
    """Build multi-line SVG chart overlaying $/lb over time across up to 6 feed types."""
    candidates = [
        row
        for row in type_rows
        if row.get("group") != "Other Feed"
        and "Feed Receipt" not in str(row.get("group") or "")
        and any(m.get("avg_per_lb") is not None for m in row.get("monthly_series") or [])
    ][:max_lines]
    if not candidates:
        return None

    all_months = sorted(
        {
            m["month"]
            for row in candidates
            for m in row["monthly_series"]
            if m.get("avg_per_lb") is not None
        }
    )
    if len(all_months) < 2:
        return None

    vals = [
        float(m["avg_per_lb"])
        for row in candidates
        for m in row["monthly_series"]
        if m.get("avg_per_lb") is not None
    ]
    v_min = min(vals)
    v_max = max(vals)
    if v_max - v_min < 0.02:
        y_min = max(0.0, round(v_min - 0.05, 2))
        y_max = round(v_max + 0.05, 2)
    else:
        margin = (v_max - v_min) * 0.15
        y_min = max(0.0, round(v_min - margin, 2))
        y_max = round(v_max + margin, 2)
    y_span = max(0.01, y_max - y_min)

    w, h = 620.0, 195.0
    pad_l, pad_r, pad_t, pad_b = 54.0, 22.0, 18.0, 32.0
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    n_m = len(all_months)
    x_by_month = {
        ym: pad_l + (plot_w * idx / (n_m - 1))
        for idx, ym in enumerate(all_months)
    }

    step = max(1, n_m // 6)
    x_ticks = [
        {"x": round(x_by_month[ym], 1), "label": fmt_month_label(ym)}
        for idx, ym in enumerate(all_months)
        if n_m <= 8 or idx == 0 or idx == n_m - 1 or (idx % step == 0)
    ]

    lines: list[dict] = []
    for idx, row in enumerate(candidates):
        color = SERIES_PALETTE[idx % len(SERIES_PALETTE)]
        m_pts = [m for m in row["monthly_series"] if m.get("avg_per_lb") is not None]
        dots: list[dict] = []
        poly_pts: list[str] = []
        for m in m_pts:
            x = x_by_month[m["month"]]
            val = float(m["avg_per_lb"])
            y = pad_t + plot_h * (1.0 - ((val - y_min) / y_span))
            poly_pts.append(f"{x:.1f},{y:.1f}")
            bag_s = (
                f" (${float(m['avg_bag_equiv']):.2f}/bag)"
                if m.get("avg_bag_equiv") is not None
                else (
                    f" (${float(m['hay_avg_bale']):.2f}/bale)"
                    if m.get("hay_avg_bale") is not None
                    else ""
                )
            )
            dots.append(
                {
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "label": m["label"],
                    "val_str": f"${val:.3f}/lb{bag_s}",
                }
            )
        lines.append(
            {
                "key": row["key"],
                "label": row["group"],
                "color": color,
                "avg_per_lb": row.get("avg_per_lb"),
                "points": " ".join(poly_pts),
                "has_line": len(poly_pts) >= 2,
                "dots": dots,
            }
        )

    return {
        "width": int(w),
        "height": int(h),
        "y_min": y_min,
        "y_mid": round((y_min + y_max) / 2.0, 2),
        "y_max": y_max,
        "x_ticks": x_ticks,
        "lines": lines,
    }


def _aggregate_monthly_series(records: list[dict], bag_weight: int) -> list[dict]:
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    by_month: dict[str, dict] = {}
    for r in records:
        ym = r["date"][:7] if len(r["date"]) >= 7 else ""
        if not ym:
            continue
        mb = by_month.setdefault(
            ym,
            {
                "month": ym,
                "label": fmt_month_label(ym),
                "total_spend": 0.0,
                "total_lbs": 0.0,
                "w_spend": 0.0,
                "w_lbs": 0.0,
                "hay_bale_spend": 0.0,
                "hay_bales": 0.0,
                "count": 0,
            },
        )
        mb["total_spend"] += r["cost_total"]
        mb["total_lbs"] += r["weight_lbs"]
        mb["count"] += 1
        if r["weight_lbs"] > 0:
            mb["w_spend"] += r["cost_total"]
            mb["w_lbs"] += r["weight_lbs"]
        if r["bales"] > 0:
            mb["hay_bale_spend"] += r["cost_total"]
            mb["hay_bales"] += r["bales"]

    out: list[dict] = []
    for ym in sorted(by_month):
        mb = by_month[ym]
        avg_lb = round(mb["w_spend"] / mb["w_lbs"], 4) if mb["w_lbs"] > 0 else None
        out.append(
            {
                "month": ym,
                "label": mb["label"],
                "total_spend": round(mb["total_spend"], 2),
                "total_lbs": round(mb["total_lbs"], 1),
                "avg_per_lb": avg_lb,
                "avg_bag_equiv": round(avg_lb * safe_bw, 2) if avg_lb is not None else None,
                "hay_avg_bale": (
                    round(mb["hay_bale_spend"] / mb["hay_bales"], 2)
                    if mb["hay_bales"] > 0
                    else None
                ),
                "count": mb["count"],
            }
        )
    return out


def _compute_yoy_pct(
    all_records_for_label: list[dict], selected_year: int | None
) -> tuple[float | None, str]:
    """Compute weighted $/lb YoY % change across calendar years for one feed category."""
    by_yr: dict[int, tuple[float, float]] = {}
    for r in all_records_for_label:
        yr = year_of(r["date"])
        if yr is None or r["weight_lbs"] <= 0:
            continue
        sp, lb = by_yr.get(yr, (0.0, 0.0))
        by_yr[yr] = (sp + r["cost_total"], lb + r["weight_lbs"])

    if not by_yr:
        return None, ""
    if selected_year is not None:
        cur = by_yr.get(selected_year)
        prev = by_yr.get(selected_year - 1)
        if not cur or not prev or cur[1] <= 0 or prev[1] <= 0:
            return None, ""
        cur_avg = cur[0] / cur[1]
        prev_avg = prev[0] / prev[1]
        return round(((cur_avg - prev_avg) / prev_avg) * 100.0, 1), f"{selected_year - 1}→{selected_year}"

    yrs = sorted(by_yr)
    if len(yrs) < 2:
        return None, ""
    y_prev, y_cur = yrs[-2], yrs[-1]
    cur = by_yr[y_cur]
    prev = by_yr[y_prev]
    if cur[1] <= 0 or prev[1] <= 0:
        return None, ""
    cur_avg = cur[0] / cur[1]
    prev_avg = prev[0] / prev[1]
    return round(((cur_avg - prev_avg) / prev_avg) * 100.0, 1), f"'{str(y_prev)[2:]}→'{str(y_cur)[2:]}"


def _build_type_breakdown(
    yr_feed: list[dict],
    all_feed: list[dict],
    *,
    field: str,
    selected_year: int | None,
    bag_weight: int,
) -> tuple[list[dict], dict | None]:
    """Aggregate unit stats, monthly charts, best vendor, min/med/max, and YoY by type field."""
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    grouped_yr: dict[str, list[dict]] = {}
    for r in yr_feed:
        grouped_yr.setdefault(str(r[field]), []).append(r)

    grouped_all: dict[str, list[dict]] = {}
    for r in all_feed:
        grouped_all.setdefault(str(r[field]), []).append(r)

    rows: list[dict] = []
    seen_slugs: set[str] = set()
    for lbl, recs in sorted(grouped_yr.items(), key=lambda kv: -sum(x["cost_total"] for x in kv[1])):
        base_slug = slug_key(lbl)
        s_key = base_slug
        suffix = 2
        while s_key in seen_slugs:
            s_key = f"{base_slug}-{suffix}"
            suffix += 1
        seen_slugs.add(s_key)

        tot_spend = round(sum(x["cost_total"] for x in recs), 2)
        tot_lbs = round(sum(x["weight_lbs"] for x in recs), 1)
        w_recs = [x for x in recs if x["weight_lbs"] > 0 and x["cost_per_lb"] is not None]
        w_spend = sum(x["cost_total"] for x in w_recs)
        w_lbs = sum(x["weight_lbs"] for x in w_recs)
        avg_lb = round(w_spend / w_lbs, 4) if w_lbs > 0 else None

        is_hay_only = all(x["feed_group"] == "Hay" for x in recs)
        bale_spend = sum(x["cost_total"] for x in recs if x["bales"] > 0)
        bales = sum(x["bales"] for x in recs if x["bales"] > 0)
        avg_bale = round(bale_spend / bales, 2) if bales > 0 else None

        pts = [float(x["cost_per_lb"]) for x in w_recs]
        latest_lb = round(pts[-1], 4) if pts else None
        min_lb = round(min(pts), 4) if pts else None
        max_lb = round(max(pts), 4) if pts else None
        med_lb = round(float(statistics.median(pts)), 4) if pts else None
        delta_pct = (
            round(((pts[-1] - pts[0]) / pts[0]) * 100.0, 1)
            if (len(pts) >= 2 and pts[0] > 0)
            else None
        )

        # Best named vendor for this type
        v_buckets: dict[str, tuple[str, float, float]] = {}
        for x in w_recs:
            if not x["vendor"]:
                continue
            vk = x["vendor"].lower()
            vn, vs, vl = v_buckets.get(vk, (x["vendor"], 0.0, 0.0))
            v_buckets[vk] = (vn, vs + x["cost_total"], vl + x["weight_lbs"])
        best_v_name = ""
        best_v_lb = None
        if v_buckets:
            best_entry = min(
                ((vn, vs / vl) for vn, vs, vl in v_buckets.values() if vl > 0),
                key=lambda item: item[1],
                default=None,
            )
            if best_entry:
                best_v_name = best_entry[0]
                best_v_lb = round(best_entry[1], 4)

        yoy_pct, yoy_lbl = _compute_yoy_pct(grouped_all.get(lbl, []), selected_year)
        monthly = _aggregate_monthly_series(recs, safe_bw)
        color = SERIES_PALETTE[len(rows) % len(SERIES_PALETTE)]
        chart = build_feed_chart(monthly, stroke_color=color)

        rows.append(
            {
                "key": s_key,
                "group": lbl,
                "color": color,
                "count": len(recs),
                "total_spend": tot_spend,
                "total_lbs": tot_lbs,
                "avg_per_lb": avg_lb,
                "avg_bag_equiv": (
                    round(avg_lb * safe_bw, 2)
                    if (avg_lb is not None and not is_hay_only)
                    else None
                ),
                "avg_per_bale": avg_bale,
                "min_per_lb": min_lb,
                "median_per_lb": med_lb,
                "max_per_lb": max_lb,
                "latest_per_lb": latest_lb,
                "delta_pct": delta_pct,
                "yoy_pct": yoy_pct,
                "yoy_label": yoy_lbl,
                "best_vendor": best_v_name,
                "best_vendor_per_lb": best_v_lb,
                "monthly_series": monthly,
                "chart": chart,
            }
        )

    compare_chart = build_multi_series_feed_chart(rows)
    return rows, compare_chart


def _build_vendor_type_matrix(
    yr_feed: list[dict], *, field: str, bag_weight: int
) -> tuple[list[dict], float]:
    """Apples-to-apples Vendor x Feed Type comparison & estimated missed savings."""
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    by_type_vendor: dict[str, dict[str, dict]] = {}
    for r in yr_feed:
        if not r["vendor"] or r["weight_lbs"] <= 0:
            continue
        t_lbl = str(r[field])
        vk = r["vendor"].lower()
        t_map = by_type_vendor.setdefault(t_lbl, {})
        vb = t_map.setdefault(
            vk,
            {
                "vendor": r["vendor"],
                "count": 0,
                "total_spend": 0.0,
                "delivery_spend": 0.0,
                "total_lbs": 0.0,
                "bale_spend": 0.0,
                "bales": 0.0,
                "is_hay": r["feed_group"] == "Hay",
            },
        )
        vb["count"] += 1
        vb["total_spend"] += r["cost_total"]
        vb["delivery_spend"] += float(r.get("delivery_fee") or 0.0)
        vb["total_lbs"] += r["weight_lbs"]
        if r["bales"] > 0:
            vb["bale_spend"] += r["cost_total"]
            vb["bales"] += r["bales"]

    matrix_rows: list[dict] = []
    total_savings = 0.0
    for t_lbl, v_map in by_type_vendor.items():
        if not v_map:
            continue
        v_list: list[dict] = []
        is_hay = all(v["is_hay"] for v in v_map.values())
        for vb in v_map.values():
            avg_lb = round(vb["total_spend"] / vb["total_lbs"], 4) if vb["total_lbs"] > 0 else None
            avg_bale = round(vb["bale_spend"] / vb["bales"], 2) if vb["bales"] > 0 else None
            v_list.append(
                {
                    "vendor": vb["vendor"],
                    "count": vb["count"],
                    "total_lbs": round(vb["total_lbs"], 1),
                    "total_spend": round(vb["total_spend"], 2),
                    "delivery_spend": round(vb["delivery_spend"], 2),
                    "avg_per_lb": avg_lb,
                    "avg_bag_equiv": round(avg_lb * safe_bw, 2) if (avg_lb is not None and not is_hay) else None,
                    "avg_per_bale": avg_bale,
                    "is_cheapest": False,
                    "diff_pct_vs_best": 0.0,
                }
            )
        v_list.sort(key=lambda item: (item["avg_per_lb"] is None, item["avg_per_lb"] or 0.0, -item["total_spend"]))
        priced = [v for v in v_list if v["avg_per_lb"] is not None]
        best_lb = priced[0]["avg_per_lb"] if priced else None
        best_vendor = priced[0]["vendor"] if priced else ""
        savings = 0.0
        if len(priced) >= 2 and best_lb and best_lb > 0:
            priced[0]["is_cheapest"] = True
            for v in priced[1:]:
                diff_lb = v["avg_per_lb"] - best_lb
                if diff_lb > 0:
                    savings += diff_lb * v["total_lbs"]
                v["diff_pct_vs_best"] = round((diff_lb / best_lb) * 100.0, 1)
        savings = round(savings, 2)
        total_savings += savings
        matrix_rows.append(
            {
                "type_label": t_lbl,
                "is_hay": is_hay,
                "vendor_count": len(priced),
                "best_vendor": best_vendor,
                "best_per_lb": best_lb,
                "potential_savings": savings,
                "total_spend": round(sum(v["total_spend"] for v in v_list), 2),
                "vendors": v_list,
            }
        )

    matrix_rows.sort(
        key=lambda m: (
            0 if m["vendor_count"] >= 2 else 1,
            -m["potential_savings"],
            -m["total_spend"],
        )
    )
    return matrix_rows, round(total_savings, 2)


def compute_preset_calibrations(
    user_id: int, all_feed_records: list[dict], bag_weight: int
) -> list[dict]:
    """Compare trailing actual bag prices against species-specific Starter/Grower & Layer/Scratch presets."""
    catalog = get_species_catalog(user_id=user_id)
    layer_cfg = get_layer_settings(user_id)
    cutoff_90 = (local_today() - timedelta(days=90)).isoformat()
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))

    targets: list[tuple[str, str, str, float]] = []  # (kind, species_key, label, preset_price)
    if catalog:
        # Deduplicate by display species (prefer 'chicken chicks' over 'chicken eggs')
        by_disp: dict[str, dict] = {}
        for sp_key, cfg in catalog.items():
            disp = format_species_display(sp_key)
            prev = by_disp.get(disp)
            if prev is None or (sp_key.endswith("chicks") and "egg" in prev["_key"]):
                by_disp[disp] = {**cfg, "_key": sp_key}
        for disp, cfg in sorted(by_disp.items()):
            st_p = float(cfg.get("starter_bag_price") or 0.0)
            gr_p = float(cfg.get("grower_bag_price") or 0.0)
            if st_p > 0:
                targets.append(("starter", disp.lower(), f"{disp} · Starter", round(st_p, 2)))
            if gr_p > 0:
                targets.append(("grower", disp.lower(), f"{disp} · Grower", round(gr_p, 2)))

    targets.append(("layer", "", "Layer Feed", round(float(layer_cfg.get("bag_price") or 0.0), 2)))
    targets.append(("scratch", "", "Scratch Grain", round(float(layer_cfg.get("scratch_bag_price") or 0.0), 2)))

    calibrations: list[dict] = []
    for kind, sp_key, lbl, preset_price in targets:
        matching = [
            r
            for r in all_feed_records
            if r["preset_kind"] == kind
            and (not sp_key or r["species_key"] == sp_key)
            and (r["weight_lbs"] > 0 or r["bags"] > 0)
        ]
        if not matching:
            continue
        recent = [r for r in matching if r["date"] >= cutoff_90]
        sample = recent if recent else matching[-6:]
        w_lbs = sum(r["weight_lbs"] for r in sample)
        w_cost = sum(r["cost_total"] for r in sample)
        if w_lbs > 0:
            actual_bag = round((w_cost / w_lbs) * safe_bw, 2)
        else:
            tot_bags = sum(r["bags"] for r in sample)
            actual_bag = round(w_cost / tot_bags, 2) if tot_bags > 0 else 0.0
        if actual_bag <= 0:
            continue
        diff_ratio = abs(actual_bag - preset_price) / max(preset_price, 0.01)
        if diff_ratio < 0.05:
            continue
        delta_pct = round(((actual_bag - preset_price) / max(preset_price, 0.01)) * 100.0, 1)
        calibrations.append(
            {
                "kind": kind,
                "species_key": sp_key,
                "label": lbl,
                "actual_bag_price": actual_bag,
                "preset_bag_price": preset_price,
                "delta_pct": delta_pct,
                "sample_count": len(sample),
            }
        )
    return calibrations


def _apply_delivery_view(records: list[dict], *, include_delivery: bool, bag_weight: int) -> list[dict]:
    """Return records priced either at delivered (landed) cost or base shelf price."""
    if include_delivery:
        return records
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    adjusted: list[dict] = []
    for r in records:
        cost = round(float(r.get("base_cost_total", r["cost_total"]) or 0.0), 2)
        lbs = float(r["weight_lbs"] or 0.0)
        bags = float(r["bags"] or 0.0)
        bales = float(r["bales"] or 0.0)
        cpl = (cost / lbs) if lbs > 0 else None
        cpb = (cost / bales) if bales > 0 else None
        is_hay = r["feed_group"] == "Hay"
        bag_eq = (
            round(cpl * safe_bw, 2)
            if (cpl is not None and not is_hay)
            else (round(cost / bags, 2) if bags > 0 else None)
        )
        adjusted.append(
            {
                **r,
                "cost_total": cost,
                "cost_per_lb": round(cpl, 4) if cpl is not None else None,
                "bag_equiv_price": bag_eq,
                "cost_per_bale": round(cpb, 2) if cpb is not None else None,
            }
        )
    return adjusted


def compute_feed_insights(
    user_id: int,
    *,
    year: int | None,
    all_feed: list[dict],
    bag_weight: int,
    include_delivery: bool = True,
) -> dict:
    """Compute Feed KPIs, monthly overall & per-type trends, vendor matrices, outliers, and presets."""
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    view_all_feed = _apply_delivery_view(
        all_feed, include_delivery=include_delivery, bag_weight=safe_bw
    )
    yr_feed = [r for r in view_all_feed if year is None or year_of(r["date"]) == year]

    total_feed_spend = round(sum(r["cost_total"] for r in yr_feed), 2)
    total_delivery_spend = round(sum(float(r.get("delivery_fee") or 0.0) for r in yr_feed), 2)
    delivery_entry_count = sum(1 for r in yr_feed if float(r.get("delivery_fee") or 0.0) > 0)
    total_feed_lbs = round(sum(r["weight_lbs"] for r in yr_feed), 1)
    weighted_recs = [r for r in yr_feed if r["weight_lbs"] > 0]
    w_spend = sum(r["cost_total"] for r in weighted_recs)
    w_lbs = sum(r["weight_lbs"] for r in weighted_recs)
    avg_cost_per_lb = round(w_spend / w_lbs, 4) if w_lbs > 0 else None
    avg_bag_equiv = round((w_spend / w_lbs) * safe_bw, 2) if w_lbs > 0 else None

    hay_recs = [r for r in yr_feed if r["feed_group"] == "Hay"]
    hay_spend = round(sum(r["cost_total"] for r in hay_recs), 2)
    hay_bales = round(sum(r["bales"] for r in hay_recs), 1)
    hay_bale_spend = sum(r["cost_total"] for r in hay_recs if r["bales"] > 0)
    hay_avg_bale = round(hay_bale_spend / hay_bales, 2) if hay_bales > 0 else None

    unweighted_recs = [r for r in yr_feed if r["weight_lbs"] <= 0 and r["bales"] <= 0]
    missing_vendor_count = sum(1 for r in yr_feed if not r["vendor"])
    named_vendors = {r["vendor"].lower() for r in yr_feed if r["vendor"]}

    feed_monthly_series = _aggregate_monthly_series(yr_feed, safe_bw)
    feed_chart = build_feed_chart(feed_monthly_series)

    feed_by_species_type, feed_compare_chart_species = _build_type_breakdown(
        yr_feed, view_all_feed, field="feed_subtype", selected_year=year, bag_weight=safe_bw
    )
    feed_by_type, feed_compare_chart_broad = _build_type_breakdown(
        yr_feed, view_all_feed, field="feed_group", selected_year=year, bag_weight=safe_bw
    )

    vendor_matrix_species, total_savings_species = _build_vendor_type_matrix(
        yr_feed, field="feed_subtype", bag_weight=safe_bw
    )
    vendor_matrix_broad, total_savings_broad = _build_vendor_type_matrix(
        yr_feed, field="feed_group", bag_weight=safe_bw
    )

    # Legacy Vendor Price Comparison (overall summary table preserved cleanly)
    by_vendor: dict[str, dict] = {}
    for r in yr_feed:
        v_raw = r["vendor"] or "Unspecified"
        v_key = v_raw.lower() if r["vendor"] else "__unspecified__"
        vb = by_vendor.setdefault(
            v_key,
            {
                "vendor": v_raw,
                "is_named": bool(r["vendor"]),
                "count": 0,
                "total_spend": 0.0,
                "delivery_spend": 0.0,
                "total_lbs": 0.0,
                "w_spend": 0.0,
                "w_lbs": 0.0,
                "grain_spend": 0.0,
                "grain_lbs": 0.0,
                "bale_spend": 0.0,
                "bales": 0.0,
                "type_spend": {},
            },
        )
        fg = r["feed_group"]
        vb["count"] += 1
        vb["total_spend"] += r["cost_total"]
        vb["delivery_spend"] += float(r.get("delivery_fee") or 0.0)
        vb["total_lbs"] += r["weight_lbs"]
        if r["weight_lbs"] > 0:
            vb["w_spend"] += r["cost_total"]
            vb["w_lbs"] += r["weight_lbs"]
            if fg != "Hay":
                vb["grain_spend"] += r["cost_total"]
                vb["grain_lbs"] += r["weight_lbs"]
        if r["bales"] > 0:
            vb["bale_spend"] += r["cost_total"]
            vb["bales"] += r["bales"]
        vb["type_spend"][fg] = vb["type_spend"].get(fg, 0.0) + r["cost_total"]

    vendor_rows: list[dict] = []
    for vb in by_vendor.values():
        avg_lb = round(vb["w_spend"] / vb["w_lbs"], 4) if vb["w_lbs"] > 0 else None
        grain_lb = round(vb["grain_spend"] / vb["grain_lbs"], 4) if vb["grain_lbs"] > 0 else None
        top_types = ", ".join(
            k for k, _ in sorted(vb["type_spend"].items(), key=lambda kv: -kv[1])[:3]
        )
        vendor_rows.append(
            {
                "vendor": vb["vendor"],
                "is_named": vb["is_named"],
                "count": vb["count"],
                "total_spend": round(vb["total_spend"], 2),
                "delivery_spend": round(vb["delivery_spend"], 2),
                "total_lbs": round(vb["total_lbs"], 1),
                "avg_per_lb": avg_lb,
                "grain_avg_per_lb": grain_lb,
                "avg_bag_equiv": round(grain_lb * safe_bw, 2) if grain_lb is not None else None,
                "hay_avg_bale": round(vb["bale_spend"] / vb["bales"], 2) if vb["bales"] > 0 else None,
                "feed_types": top_types,
                "cheapest_grain": False,
            }
        )
    vendor_rows.sort(key=lambda v: (not v["is_named"], -v["total_spend"], v["vendor"].lower()))
    grain_vendors = [v for v in vendor_rows if v["is_named"] and v["grain_avg_per_lb"] is not None]
    if len(grain_vendors) >= 2:
        min(grain_vendors, key=lambda v: v["grain_avg_per_lb"])["cheapest_grain"] = True
    else:
        named_w = [v for v in vendor_rows if v["is_named"] and v["avg_per_lb"] is not None]
        if len(named_w) >= 2:
            min(named_w, key=lambda v: v["avg_per_lb"])["cheapest_grain"] = True

    # Species-aware outlier scan (>40% off species/subtype median when >=3 entries, else broad group)
    price_outliers: list[dict] = []
    by_sub_weighted: dict[str, list[dict]] = {}
    by_grp_weighted: dict[str, list[dict]] = {}
    for r in yr_feed:
        if r["cost_per_lb"] is not None:
            by_sub_weighted.setdefault(r["feed_subtype"], []).append(r)
            by_grp_weighted.setdefault(r["feed_group"], []).append(r)

    for r in yr_feed:
        if r["cost_per_lb"] is None:
            continue
        sub_pool = by_sub_weighted.get(r["feed_subtype"], [])
        grp_pool = by_grp_weighted.get(r["feed_group"], [])
        pool = sub_pool if len(sub_pool) >= 3 else (grp_pool if len(grp_pool) >= 3 else [])
        if not pool:
            continue
        med = float(statistics.median(x["cost_per_lb"] for x in pool))
        if med <= 0:
            continue
        ratio = (r["cost_per_lb"] - med) / med
        if abs(ratio) > 0.40:
            price_outliers.append(
                {
                    "date": r["date"],
                    "vendor": r["vendor"] or "—",
                    "feed_group": r["feed_group"],
                    "feed_subtype": r["feed_subtype"],
                    "allocation": r["allocation"],
                    "weight_lbs": r["weight_lbs"],
                    "cost_total": r["cost_total"],
                    "cost_per_lb": r["cost_per_lb"],
                    "median_per_lb": round(med, 4),
                    "pct_diff": round(ratio * 100.0, 0),
                    "source_url": r["source_url"],
                }
            )
    price_outliers.sort(key=lambda o: -abs(o["pct_diff"]))
    price_outliers = price_outliers[:10]

    preset_calibrations = compute_preset_calibrations(user_id, all_feed, safe_bw)

    return {
        "include_delivery": bool(include_delivery),
        "feed_kpis": {
            "total_feed_spend": total_feed_spend,
            "total_delivery_spend": total_delivery_spend,
            "delivery_entry_count": delivery_entry_count,
            "total_feed_lbs": total_feed_lbs,
            "avg_cost_per_lb": avg_cost_per_lb,
            "avg_bag_equiv": avg_bag_equiv,
            "hay_spend": hay_spend,
            "hay_bales": hay_bales,
            "hay_avg_bale": hay_avg_bale,
            "entry_count": len(yr_feed),
            "vendor_count": len(named_vendors),
            "unweighted_feed_count": len(unweighted_recs),
            "unweighted_feed_spend": round(sum(r["cost_total"] for r in unweighted_recs), 2),
            "missing_vendor_count": missing_vendor_count,
        },
        "feed_monthly_series": feed_monthly_series,
        "feed_chart": feed_chart,
        "feed_by_type": feed_by_type,
        "feed_by_species_type": feed_by_species_type,
        "feed_compare_chart_broad": feed_compare_chart_broad,
        "feed_compare_chart_species": feed_compare_chart_species,
        "vendor_comparison": vendor_rows,
        "vendor_type_matrix_species": vendor_matrix_species,
        "vendor_type_matrix_broad": vendor_matrix_broad,
        "total_potential_savings_species": total_savings_species,
        "total_potential_savings_broad": total_savings_broad,
        "preset_calibrations": preset_calibrations,
        "price_outliers": price_outliers,
    }
