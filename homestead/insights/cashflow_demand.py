"""Enterprise P&L, egg monthly feed cost/doz, cash-flow seasonality + 60-day forecast, & customer demand."""

from __future__ import annotations

from datetime import timedelta
import math

from homestead.config import DEFAULT_BAG_WEIGHT, format_species_display
from homestead.db.batches import (
    list_batch_harvests,
    list_batch_sales,
    list_batches,
)
from homestead.db.core import get_db_connection
from homestead.db.eggs import get_layer_settings, list_egg_logs
from homestead.db.expenses import list_farm_expenses
from homestead.db.fiber import list_fiber_mill_lots, list_fiber_shearings
from homestead.db.herds import list_herd_feed_logs, list_herds
from homestead.db.shares import effective_share_weight, list_batch_harvest_shares
from homestead.financials import compute_purchasing_schedule
from homestead.insights._common import fmt_month_label, year_of
from homestead.tax_books import build_unified_tax_books
from shared.bridge import (
    get_ledger_monthly_sales,
    get_sku_completed_sales_summary,
)
from shared.tz import local_today


def compute_enterprise_breakdown(
    user_id: int,
    *,
    merchant_id: int | None,
    year: int | None,
    all_feed_records: list[dict],
) -> tuple[list[dict], float]:
    """Compute cash spend & revenue scorecard across farm enterprises."""
    uid = int(user_id)
    batches = list_batches(user_id=uid)
    batches_by_id = {int(b["id"]): b for b in batches}
    herds = list_herds(uid, include_inactive=True)
    fiber_herd_ids = {
        int(h["id"])
        for h in herds
        if h.get("herd_type") == "fiber" or h.get("species") in ("alpaca", "sheep")
    }

    batch_feed_spend = sum(
        r["cost_total"]
        for r in all_feed_records
        if r["source"] == "batch" and (year is None or year_of(r["date"]) == year)
    )
    batch_other_spend = 0.0
    general_untagged_spend = 0.0
    for exp in list_farm_expenses(uid):
        if year is not None and year_of(exp.get("expense_date")) != year:
            continue
        amt = float(exp.get("amount") or 0.0)
        if exp.get("batch_id"):
            if str(exp.get("category") or "").strip().lower() == "feed":
                batch_feed_spend += amt
            else:
                batch_other_spend += amt
        else:
            general_untagged_spend += amt

    all_harvests = list_batch_harvests(user_id=uid)
    all_shares = list_batch_harvest_shares(user_id=uid)
    shares_by_harvest: dict[int, list[dict]] = {}
    for sh in all_shares:
        shares_by_harvest.setdefault(int(sh["harvest_id"]), []).append(sh)

    batch_rev = 0.0
    for sa in list_batch_sales(user_id=uid):
        if sa.get("allocation_type") not in ("Customer Sale", "Live Sale"):
            continue
        if year is not None and year_of(sa.get("entry_date")) != year:
            continue
        batch_rev += float(sa.get("revenue") or 0.0)

    for hv in all_harvests:
        proc = float(hv.get("processing_cost_total") or 0.0)
        if proc > 0 and (year is None or year_of(hv.get("harvest_date")) == year):
            batch_other_spend += proc

        child_shares = shares_by_harvest.get(int(hv["id"]))
        if child_shares:
            carcass_lbs = float(hv.get("dressed_lbs") or 0.0)
            b = batches_by_id.get(int(hv["batch_id"]), {})
            sp = float(b.get("sale_price_per_lb") or 0.0)
            for sh in child_shares:
                if not bool(sh.get("for_sale", 1)):
                    continue
                if str(sh.get("payment_status") or "").lower() != "paid" and str(sh.get("pickup_status") or "").lower() != "picked_up":
                    continue
                cash_yr = year_of(sh.get("paid_at")) or year_of(hv.get("harvest_date"))
                if year is not None and cash_yr != year:
                    continue
                ap = sh.get("actual_sale_price")
                batch_rev += float(ap) if ap is not None else round(effective_share_weight(sh, carcass_lbs) * sp, 2)
            continue
        if not bool(hv.get("for_sale", 1)):
            continue
        pay_stat = str(hv.get("payment_status") or "").lower()
        pick_stat = str(hv.get("pickup_status") or "").lower()
        ap = hv.get("actual_sale_price")
        if not (pay_stat == "paid" or pick_stat == "picked_up" or ap is not None):
            continue
        cash_yr = year_of(hv.get("paid_at")) or year_of(hv.get("harvest_date"))
        if year is not None and cash_yr != year:
            continue
        if ap is not None:
            batch_rev += float(ap)
        else:
            b = batches_by_id.get(int(hv["batch_id"]), {})
            batch_rev += round(float(hv.get("dressed_lbs") or 0.0) * float(b.get("sale_price_per_lb") or 0.0), 2)

    layer_feed_spend = sum(
        r["cost_total"]
        for r in all_feed_records
        if r["source"] == "layer" and (year is None or year_of(r["date"]) == year)
    )
    layer_cfg = get_layer_settings(uid)
    egg_sku_ids: set[int] = set()
    for sp_meta in (layer_cfg.get("species_meta") or {}).values():
        sid = sp_meta.get("ledger_sku_id")
        if sid:
            egg_sku_ids.add(int(sid))
    layer_rev = 0.0
    for sid in sorted(egg_sku_ids):
        _, rev = get_sku_completed_sales_summary(sid, year=year)
        layer_rev += rev

    breeding_feed_spend = 0.0
    fiber_feed_spend = 0.0
    for fl in list_herd_feed_logs(uid, limit=5000):
        if year is not None and year_of(fl.get("feed_date")) != year:
            continue
        cost = float(fl.get("cost_total") or 0.0)
        if int(fl["herd_id"]) in fiber_herd_ids:
            fiber_feed_spend += cost
        else:
            breeding_feed_spend += cost

    fiber_other_spend = 0.0
    for sh in list_fiber_shearings(uid, year=year):
        fiber_other_spend += float(sh.get("shearing_fee") or 0.0)
    fiber_sku_ids: set[int] = set()
    for lot in list_fiber_mill_lots(uid):
        dt_str = lot.get("received_date") or lot.get("sent_date") or str(lot.get("created_at") or "")[:10]
        if year is None or year_of(dt_str) == year:
            fiber_other_spend += float(lot.get("total_mill_cost") or 0.0)
        for out_item in lot.get("outputs") or []:
            if out_item.get("ledger_sku_id"):
                fiber_sku_ids.add(int(out_item["ledger_sku_id"]))

    fiber_rev = 0.0
    for sid in sorted(fiber_sku_ids):
        _, rev = get_sku_completed_sales_summary(sid, year=year)
        fiber_rev += rev

    rows = [
        {
            "key": "batches",
            "name": "Meat Batches",
            "subtitle": "Feed, processing, batch receipts & meat sales",
            "feed_spend": round(batch_feed_spend, 2),
            "other_spend": round(batch_other_spend, 2),
            "total_spend": round(batch_feed_spend + batch_other_spend, 2),
            "revenue": round(batch_rev, 2),
            "net": round(batch_rev - (batch_feed_spend + batch_other_spend), 2),
            "revenue_note": "",
            "source_url": "/batches",
        },
        {
            "key": "layers",
            "name": "Laying Flocks & Eggs",
            "subtitle": "Layer/scratch feed & linked POS egg sales",
            "feed_spend": round(layer_feed_spend, 2),
            "other_spend": 0.0,
            "total_spend": round(layer_feed_spend, 2),
            "revenue": round(layer_rev, 2) if egg_sku_ids else None,
            "net": round(layer_rev - layer_feed_spend, 2) if egg_sku_ids else None,
            "revenue_note": "" if egg_sku_ids else "Link egg SKU in Eggs → Inventory",
            "source_url": "/eggs",
        },
        {
            "key": "breeding",
            "name": "Breeding Herds",
            "subtitle": "Perennial breeding stock upkeep",
            "feed_spend": round(breeding_feed_spend, 2),
            "other_spend": 0.0,
            "total_spend": round(breeding_feed_spend, 2),
            "revenue": None,
            "net": None,
            "revenue_note": "Overhead → litters",
            "source_url": "/herds",
        },
        {
            "key": "fiber",
            "name": "Alpaca & Fiber Herds",
            "subtitle": "Grain, hay, shearing, milling & yarn POS sales",
            "feed_spend": round(fiber_feed_spend, 2),
            "other_spend": round(fiber_other_spend, 2),
            "total_spend": round(fiber_feed_spend + fiber_other_spend, 2),
            "revenue": round(fiber_rev, 2) if fiber_sku_ids else None,
            "net": round(fiber_rev - (fiber_feed_spend + fiber_other_spend), 2) if fiber_sku_ids else None,
            "revenue_note": "" if fiber_sku_ids else "Link fiber SKU in Mill Lots",
            "source_url": "/herds?tab=mill",
        },
    ]
    total_feed_all = sum(r["feed_spend"] for r in rows)
    for r in rows:
        r["feed_share_pct"] = (
            round((r["feed_spend"] / total_feed_all) * 100.0, 1)
            if total_feed_all > 0
            else 0.0
        )
    return rows, round(general_untagged_spend, 2)


def compute_egg_monthly_cost(user_id: int, *, year: int | None) -> dict:
    """Compute monthly egg feed cost per usable dozen across egg_logs & layer_feed_logs."""
    uid = int(user_id)
    eggs_by_m: dict[str, int] = {}
    for e in list_egg_logs(uid, species="all", limit=5000):
        d = str(e.get("log_date") or "")[:10]
        if year is not None and year_of(d) != year:
            continue
        usable = max(0, int(e.get("total_collected") or 0) - int(e.get("cracked_unusable") or 0))
        if len(d) >= 7:
            ym = d[:7]
            eggs_by_m[ym] = eggs_by_m.get(ym, 0) + usable

    feed_by_m: dict[str, float] = {}
    with get_db_connection() as conn:
        l_rows = conn.execute(
            "SELECT feed_date, cost_total FROM layer_feed_logs WHERE user_id = ?",
            (uid,),
        ).fetchall()
    for r in l_rows:
        d = str(r["feed_date"] or "")[:10]
        if year is not None and year_of(d) != year:
            continue
        if len(d) >= 7:
            ym = d[:7]
            feed_by_m[ym] = feed_by_m.get(ym, 0.0) + float(r["cost_total"] or 0.0)

    months = sorted(set(eggs_by_m) | set(feed_by_m), reverse=True)
    rows: list[dict] = []
    tot_eggs = 0
    tot_feed = 0.0
    tracked_eggs = 0
    tracked_feed = 0.0
    for ym in months:
        eggs = eggs_by_m.get(ym, 0)
        fc = round(feed_by_m.get(ym, 0.0), 2)
        doz = round(eggs / 12.0, 2)
        cpd = round(fc / doz, 2) if (doz > 0 and fc > 0) else None
        tot_eggs += eggs
        tot_feed += fc
        if eggs > 0 and fc > 0:
            tracked_eggs += eggs
            tracked_feed += fc
        rows.append(
            {
                "month": ym,
                "label": fmt_month_label(ym),
                "usable_eggs": eggs,
                "dozens": round(doz, 1),
                "feed_cost": fc,
                "cost_per_dozen": cpd,
            }
        )
    tot_doz = tot_eggs / 12.0
    tracked_doz = tracked_eggs / 12.0
    priced_rows = [r for r in rows if r["cost_per_dozen"] is not None]
    best = min(priced_rows, key=lambda r: r["cost_per_dozen"]) if priced_rows else None
    worst = max(priced_rows, key=lambda r: r["cost_per_dozen"]) if priced_rows else None
    return {
        "months": rows,
        "total_eggs": tot_eggs,
        "total_dozens": round(tot_doz, 1),
        "total_feed_cost": round(tot_feed, 2),
        "tracked_month_count": len(priced_rows),
        "tracked_dozens": round(tracked_doz, 1),
        "tracked_feed_cost": round(tracked_feed, 2),
        "avg_cost_per_dozen": round(tracked_feed / tracked_doz, 2) if (tracked_doz > 0 and tracked_feed > 0) else None,
        "best_month": best,
        "worst_month": worst,
    }


def _build_cashflow_svg(months: list[dict]) -> dict | None:
    if not months:
        return None
    w, h = 620.0, 195.0
    pad_l, pad_r, pad_t, pad_b = 56.0, 16.0, 18.0, 32.0
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    max_val = max((max(m["cash_in"], m["cash_out"]) for m in months), default=100.0)
    y_max = max(50.0, round(max_val * 1.12, 0))
    n = len(months)
    slot_w = plot_w / max(1, n)
    bar_w = max(5.0, min(18.0, (slot_w - 6.0) / 2.2))

    bars: list[dict] = []
    step = max(1, n // 8)
    for idx, m in enumerate(months):
        cx = pad_l + slot_w * (idx + 0.5)
        in_h = round((m["cash_in"] / y_max) * plot_h, 1) if y_max > 0 else 0.0
        out_h = round((m["cash_out"] / y_max) * plot_h, 1) if y_max > 0 else 0.0
        bars.append(
            {
                "label": m["label"],
                "show_tick": n <= 12 or idx == 0 or idx == n - 1 or (idx % step == 0),
                "tick_x": round(cx, 1),
                "in_x": round(cx - bar_w - 1.0, 1),
                "in_y": round(pad_t + plot_h - in_h, 1),
                "in_h": max(0.0, in_h),
                "out_x": round(cx + 1.0, 1),
                "out_y": round(pad_t + plot_h - out_h, 1),
                "out_h": max(0.0, out_h),
                "bar_w": round(bar_w, 1),
                "in_title": f"{m['label']} Cash In: ${m['cash_in']:,.2f}",
                "out_title": f"{m['label']} Cash Out: ${m['cash_out']:,.2f}",
            }
        )
    return {
        "width": int(w),
        "height": int(h),
        "base_y": int(pad_t + plot_h),
        "y_max": round(y_max, 0),
        "y_mid": round(y_max / 2.0, 0),
        "bars": bars,
    }


def compute_cashflow_seasonality(
    user_id: int,
    *,
    merchant_id: int | None,
    year: int | None,
    tax_books: dict | None,
    schedules: list[dict],
    bag_weight: int,
) -> dict:
    """Compute monthly Cash In vs. Cash Out seasonality plus 60-day planned outlay forecast."""
    uid = int(user_id)
    books = tax_books if tax_books is not None else build_unified_tax_books(uid, merchant_id=merchant_id, tax_year=year)
    out_buckets: dict[str, dict[str, float]] = {}
    for e in books.get("entries") or []:
        ym = str(e.get("date") or "")[:7]
        if len(ym) != 7 or ym[4] != "-":
            continue
        amt = float(e.get("amount") or 0.0)
        b = out_buckets.setdefault(ym, {"feed": 0.0, "proc": 0.0, "other": 0.0, "total": 0.0})
        cat = str(e.get("category") or "")
        if cat == "Feed":
            b["feed"] += amt
        elif cat == "Processing":
            b["proc"] += amt
        else:
            b["other"] += amt
        b["total"] += amt

    in_by_m: dict[str, float] = {}
    for ym, amt in get_ledger_monthly_sales(merchant_id, year=year).items():
        in_by_m[ym] = in_by_m.get(ym, 0.0) + float(amt)

    batches = list_batches(user_id=uid)
    batches_by_id = {int(b["id"]): b for b in batches}
    for sa in list_batch_sales(user_id=uid):
        if sa.get("allocation_type") not in ("Customer Sale", "Live Sale"):
            continue
        dt_str = str(sa.get("entry_date") or "")[:10]
        if year is not None and year_of(dt_str) != year:
            continue
        ym = dt_str[:7]
        if len(ym) == 7 and ym[4] == "-":
            in_by_m[ym] = in_by_m.get(ym, 0.0) + float(sa.get("revenue") or 0.0)

    all_harvests = list_batch_harvests(user_id=uid)
    all_shares = list_batch_harvest_shares(user_id=uid)
    shares_by_harvest: dict[int, list[dict]] = {}
    for sh in all_shares:
        shares_by_harvest.setdefault(int(sh["harvest_id"]), []).append(sh)

    for hv in all_harvests:
        child_shares = shares_by_harvest.get(int(hv["id"]))
        carcass_lbs = float(hv.get("dressed_lbs") or 0.0)
        b = batches_by_id.get(int(hv["batch_id"]), {})
        sp = float(b.get("sale_price_per_lb") or 0.0)
        if child_shares:
            for sh in child_shares:
                if not bool(sh.get("for_sale", 1)):
                    continue
                if str(sh.get("payment_status") or "").lower() != "paid" and str(sh.get("pickup_status") or "").lower() != "picked_up":
                    continue
                cash_dt = str(sh.get("paid_at") or hv.get("harvest_date") or "")[:10]
                if year is not None and year_of(cash_dt) != year:
                    continue
                ym = cash_dt[:7]
                if len(ym) == 7 and ym[4] == "-":
                    ap = sh.get("actual_sale_price")
                    rev = float(ap) if ap is not None else round(effective_share_weight(sh, carcass_lbs) * sp, 2)
                    in_by_m[ym] = in_by_m.get(ym, 0.0) + rev
            continue
        if not bool(hv.get("for_sale", 1)):
            continue
        pay_stat = str(hv.get("payment_status") or "").lower()
        pick_stat = str(hv.get("pickup_status") or "").lower()
        ap = hv.get("actual_sale_price")
        if not (pay_stat == "paid" or pick_stat == "picked_up" or ap is not None):
            continue
        cash_dt = str(hv.get("paid_at") or hv.get("harvest_date") or "")[:10]
        if year is not None and year_of(cash_dt) != year:
            continue
        ym = cash_dt[:7]
        if len(ym) == 7 and ym[4] == "-":
            rev = float(ap) if ap is not None else round(carcass_lbs * sp, 2)
            in_by_m[ym] = in_by_m.get(ym, 0.0) + rev

    all_yms = sorted(set(out_buckets) | set(in_by_m))
    months: list[dict] = []
    cum_net = 0.0
    for ym in all_yms:
        ob = out_buckets.get(ym, {"feed": 0.0, "proc": 0.0, "other": 0.0, "total": 0.0})
        c_in = round(in_by_m.get(ym, 0.0), 2)
        c_out = round(ob["total"], 2)
        net = round(c_in - c_out, 2)
        cum_net = round(cum_net + net, 2)
        months.append(
            {
                "month": ym,
                "label": fmt_month_label(ym),
                "cash_in": c_in,
                "cash_out": c_out,
                "feed_out": round(ob["feed"], 2),
                "proc_out": round(ob["proc"], 2),
                "other_out": round(ob["other"], 2),
                "net_cash": net,
                "cum_net": cum_net,
            }
        )

    chart = _build_cashflow_svg(months)

    # 60-Day Planned Cash-Outlay Forecast
    today = local_today()
    today_iso = today.isoformat()
    horizon_iso = (today + timedelta(days=60)).isoformat()
    active_scheds = [
        s
        for s in schedules
        if s["batch"].get("active", 1)
        and not s.get("historic_incomplete")
        and not s.get("is_fully_harvested")
    ]
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    events, _ = compute_purchasing_schedule(active_scheds, bag_weight=safe_bw)
    upcoming_events = [
        e for e in events if today_iso <= str(e.get("Date") or "") <= horizon_iso
    ]
    scheduled_total = round(sum(float(e.get("Cost ($)") or 0.0) for e in upcoming_events), 2)

    cutoff_90 = (today - timedelta(days=90)).isoformat()
    with get_db_connection() as conn:
        l_90 = float(
            conn.execute(
                "SELECT COALESCE(SUM(cost_total), 0) FROM layer_feed_logs WHERE user_id = ? AND feed_date >= ?",
                (uid, cutoff_90),
            ).fetchone()[0]
            or 0.0
        )
        h_90 = float(
            conn.execute(
                "SELECT COALESCE(SUM(cost_total), 0) FROM herd_feed_logs WHERE user_id = ? AND feed_date >= ?",
                (uid, cutoff_90),
            ).fetchone()[0]
            or 0.0
        )
    recurring_monthly = round((l_90 + h_90) / 3.0, 2)
    recurring_60d = round(recurring_monthly * 2.0, 2)

    return {
        "months": list(reversed(months)),
        "chart": chart,
        "total_in": round(sum(m["cash_in"] for m in months), 2),
        "total_out": round(sum(m["cash_out"] for m in months), 2),
        "net_cash": round(sum(m["net_cash"] for m in months), 2),
        "forecast_60d": {
            "start_date": today_iso,
            "end_date": horizon_iso,
            "events": upcoming_events,
            "scheduled_total": scheduled_total,
            "monthly_recurring_feed": recurring_monthly,
            "recurring_60d_est": recurring_60d,
            "projected_60d_total": round(scheduled_total + recurring_60d, 2),
        },
    }


def compute_customer_demand(
    user_id: int, *, year: int | None, schedules: list[dict]
) -> dict:
    """Compute customer retention, payment mix, waitlist overflow, and next-season headcount sizing."""
    uid = int(user_id)
    with get_db_connection() as conn:
        cust_rows = conn.execute(
            "SELECT id, name FROM customers WHERE user_id = ?", (uid,)
        ).fetchall()
        batch_rows = conn.execute(
            "SELECT id, name, species, start_date, sale_price_per_lb, historic_incomplete FROM batches WHERE user_id = ?",
            (uid,),
        ).fetchall()
        bh_rows = conn.execute(
            """
            SELECT bh.*
            FROM batch_harvests bh
            JOIN batches b ON b.id = bh.batch_id
            WHERE b.user_id = ? AND COALESCE(bh.for_sale, 1) = 1
              AND NOT EXISTS (SELECT 1 FROM harvest_shares hs0 WHERE hs0.harvest_id = bh.id)
            """,
            (uid,),
        ).fetchall()
        hs_rows = conn.execute(
            """
            SELECT hs.*, bh.harvest_date, bh.dressed_lbs AS carcass_lbs
            FROM harvest_shares hs
            JOIN batch_harvests bh ON bh.id = hs.harvest_id
            JOIN batches b ON b.id = hs.batch_id
            WHERE b.user_id = ? AND COALESCE(hs.for_sale, 1) = 1
            """,
            (uid,),
        ).fetchall()
        bs_rows = conn.execute(
            """
            SELECT bs.*
            FROM batch_sales bs
            JOIN batches b ON b.id = bs.batch_id
            WHERE b.user_id = ? AND bs.allocation_type IN ('Customer Sale', 'Live Sale')
            """,
            (uid,),
        ).fetchall()
        po_rows = conn.execute(
            "SELECT * FROM batch_preorders WHERE user_id = ? AND status IN ('reserved', 'waitlist')",
            (uid,),
        ).fetchall()

    cust_name = {int(c["id"]): str(c["name"]) for c in cust_rows}
    batches_by_id = {int(b["id"]): dict(b) for b in batch_rows}

    lifetime_batches: dict[int, set[int]] = {}
    period_cust: dict[int, dict] = {}
    payment_totals: dict[str, dict] = {}
    sp_sold_equiv: dict[str, float] = {}

    def _record_order(
        *,
        cid: int | None,
        bid: int,
        dt_str: str,
        equiv: float,
        lbs: float,
        spend: float,
        pm_raw: str,
    ) -> None:
        if cid:
            lifetime_batches.setdefault(cid, set()).add(bid)
        if year is not None and year_of(dt_str) != year:
            return
        b = batches_by_id.get(bid, {})
        sp_disp = format_species_display(b.get("species") or "")
        sp_sold_equiv[sp_disp] = round(sp_sold_equiv.get(sp_disp, 0.0) + equiv, 2)

        pm = str(pm_raw or "").strip().lower() or "untagged"
        pb = payment_totals.setdefault(pm, {"method": pm, "label": pm.capitalize() if pm != "untagged" else "Untagged", "count": 0, "amount": 0.0})
        pb["count"] += 1
        pb["amount"] = round(pb["amount"] + spend, 2)

        if cid:
            cb = period_cust.setdefault(
                cid,
                {
                    "customer_id": cid,
                    "name": cust_name.get(cid, f"Customer #{cid}"),
                    "batches": set(),
                    "order_units": 0.0,
                    "total_lbs": 0.0,
                    "total_spend": 0.0,
                    "pm_counts": {},
                },
            )
            cb["batches"].add(bid)
            cb["order_units"] = round(cb["order_units"] + equiv, 2)
            cb["total_lbs"] = round(cb["total_lbs"] + lbs, 1)
            cb["total_spend"] = round(cb["total_spend"] + spend, 2)
            if pm != "untagged":
                cb["pm_counts"][pm] = cb["pm_counts"].get(pm, 0) + 1

    for bh in bh_rows:
        pay_s = str(bh["payment_status"] or "").lower()
        pick_s = str(bh["pickup_status"] or "").lower()
        ap = bh["actual_sale_price"]
        if not (pay_s == "paid" or pick_s == "picked_up" or ap is not None):
            continue
        bid = int(bh["batch_id"])
        b = batches_by_id.get(bid, {})
        lbs = float(bh["dressed_lbs"] or 0.0)
        spend = float(ap) if ap is not None else round(lbs * float(b.get("sale_price_per_lb") or 0.0), 2)
        dt_s = str(bh["paid_at"] or bh["harvest_date"] or "")[:10]
        _record_order(
            cid=int(bh["customer_id"]) if bh["customer_id"] else None,
            bid=bid,
            dt_str=dt_s,
            equiv=float(bh["head_count"] or 1),
            lbs=lbs,
            spend=spend,
            pm_raw=bh["payment_method"] or "",
        )

    for sh in hs_rows:
        pay_s = str(sh["payment_status"] or "").lower()
        pick_s = str(sh["pickup_status"] or "").lower()
        ap = sh["actual_sale_price"]
        if not (pay_s == "paid" or pick_s == "picked_up" or ap is not None):
            continue
        bid = int(sh["batch_id"])
        b = batches_by_id.get(bid, {})
        lbs = effective_share_weight(dict(sh), float(sh["carcass_lbs"] or 0.0))
        spend = float(ap) if ap is not None else round(lbs * float(b.get("sale_price_per_lb") or 0.0), 2)
        dt_s = str(sh["paid_at"] or sh["harvest_date"] or "")[:10]
        _record_order(
            cid=int(sh["customer_id"]) if sh["customer_id"] else None,
            bid=bid,
            dt_str=dt_s,
            equiv=float(sh["share_fraction"] or 1.0),
            lbs=lbs,
            spend=spend,
            pm_raw=sh["payment_method"] or "",
        )

    for bs in bs_rows:
        bid = int(bs["batch_id"])
        hc = int(bs["head_count"] or 0)
        equiv = float(hc if hc > 0 else (1 if bs["allocation_type"] == "Live Sale" else 0))
        _record_order(
            cid=int(bs["customer_id"]) if bs["customer_id"] else None,
            bid=bid,
            dt_str=str(bs["entry_date"] or "")[:10],
            equiv=equiv,
            lbs=float(bs["weight_lbs"] or 0.0),
            spend=float(bs["revenue"] or 0.0),
            pm_raw=bs["payment_method"] or "",
        )

    for po in po_rows:
        if po["status"] == "reserved" and po["customer_id"]:
            lifetime_batches.setdefault(int(po["customer_id"]), set()).add(int(po["batch_id"]))

    unique_buyers = len(period_cust)
    repeat_buyers = sum(1 for cid in period_cust if len(lifetime_batches.get(cid, set())) >= 2)
    repeat_rate = round((repeat_buyers / unique_buyers) * 100.0, 1) if unique_buyers > 0 else 0.0
    total_cust_spend = round(sum(c["total_spend"] for c in period_cust.values()), 2)
    avg_spend = round(total_cust_spend / unique_buyers, 2) if unique_buyers > 0 else 0.0

    top_customers: list[dict] = []
    for cb in sorted(period_cust.values(), key=lambda x: (-x["total_spend"], -x["order_units"], x["name"].lower()))[:10]:
        lt_cnt = len(lifetime_batches.get(cb["customer_id"], set()))
        prim_pm = (
            max(cb["pm_counts"].items(), key=lambda kv: kv[1])[0].capitalize()
            if cb["pm_counts"]
            else "—"
        )
        top_customers.append(
            {
                "name": cb["name"],
                "batches_count": len(cb["batches"]),
                "lifetime_batches": lt_cnt,
                "is_repeat": lt_cnt >= 2,
                "order_units": cb["order_units"],
                "total_lbs": cb["total_lbs"],
                "total_spend": cb["total_spend"],
                "primary_payment": prim_pm,
            }
        )

    tot_pm_amt = sum(p["amount"] for p in payment_totals.values())
    payment_mix = []
    for p in sorted(payment_totals.values(), key=lambda x: -x["amount"]):
        p["pct"] = round((p["amount"] / tot_pm_amt) * 100.0, 1) if tot_pm_amt > 0 else 0.0
        payment_mix.append(p)

    # Pre-order demand, share mix & next-season headcount sizing per species
    sp_reserved: dict[str, float] = {}
    sp_waitlist: dict[str, float] = {}
    sp_half_shares: dict[str, int] = {}
    sp_whole_shares: dict[str, int] = {}
    for po in po_rows:
        bid = int(po["batch_id"])
        b = batches_by_id.get(bid, {})
        dt_ref = str(b.get("start_date") or po["created_at"] or "")[:10]
        if year is not None and year_of(dt_ref) != year:
            continue
        sp_disp = format_species_display(b.get("species") or "")
        qty = int(po["quantity"] or 1)
        frac = float(po["share_fraction"] or 1.0)
        eq = round(qty * frac, 2)
        if po["status"] == "reserved":
            sp_reserved[sp_disp] = round(sp_reserved.get(sp_disp, 0.0) + eq, 2)
            if abs(frac - 0.5) < 0.05 or "half" in str(po["share_label"] or "").lower():
                sp_half_shares[sp_disp] = sp_half_shares.get(sp_disp, 0) + qty
            elif abs(frac - 1.0) < 0.05:
                sp_whole_shares[sp_disp] = sp_whole_shares.get(sp_disp, 0) + qty
        elif po["status"] == "waitlist":
            sp_waitlist[sp_disp] = round(sp_waitlist.get(sp_disp, 0.0) + eq, 2)

    sp_surv: dict[str, tuple[int, int, int]] = {}  # disp -> (batches, init, surv)
    for s in schedules:
        if s.get("historic_incomplete"):
            continue
        b = s["batch"]
        sp_disp = format_species_display(b.get("species") or "")
        if year is not None and year_of(b.get("start_date")) != year and (not s.get("proc_date") or s["proc_date"].year != year):
            continue
        bc, ii, ss = sp_surv.get(sp_disp, (0, 0, 0))
        sp_surv[sp_disp] = (bc + 1, ii + int(s.get("initial_quantity") or 0), ss + int(s.get("surviving_quantity") or 0))

    all_demand_sp = sorted(set(sp_sold_equiv) | set(sp_reserved) | set(sp_waitlist))
    species_demand: list[dict] = []
    for sp_disp in all_demand_sp:
        sold_eq = round(sp_sold_equiv.get(sp_disp, 0.0), 1)
        res_eq = round(sp_reserved.get(sp_disp, 0.0), 1)
        wait_eq = round(sp_waitlist.get(sp_disp, 0.0), 1)
        tot_demand = round(max(sold_eq, res_eq) + wait_eq, 1)
        bc, ii, ss = sp_surv.get(sp_disp, (1, 0, 0))
        surv_rate = max(0.50, min(1.0, ss / ii)) if ii > 0 else 0.92
        per_batch_demand = tot_demand / max(1, bc)
        suggested_head = int(math.ceil(per_batch_demand / surv_rate)) if per_batch_demand > 0 else 0
        species_demand.append(
            {
                "species": sp_disp,
                "batches_in_period": bc,
                "sold_equiv": sold_eq,
                "reserved_equiv": res_eq,
                "waitlist_equiv": wait_eq,
                "total_demand_equiv": tot_demand,
                "half_shares": sp_half_shares.get(sp_disp, 0),
                "whole_shares": sp_whole_shares.get(sp_disp, 0),
                "survival_pct": round(surv_rate * 100.0, 1),
                "suggested_next_head": suggested_head,
            }
        )
    species_demand.sort(key=lambda r: -r["total_demand_equiv"])

    return {
        "unique_buyers": unique_buyers,
        "repeat_buyers": repeat_buyers,
        "repeat_rate_pct": repeat_rate,
        "total_cust_spend": total_cust_spend,
        "avg_spend_per_buyer": avg_spend,
        "payment_mix": payment_mix,
        "species_demand": species_demand,
        "top_customers": top_customers,
    }
