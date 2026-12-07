"""Batch benchmarks, mortality sunk-feed impact, home freezer + egg value, and target-margin pricing."""

from __future__ import annotations

from datetime import timedelta

from homestead.config import DEFAULT_BAG_WEIGHT, format_species_display
from homestead.db.batches import list_batch_losses
from homestead.db.core import get_species_catalog
from homestead.db.eggs import get_layer_settings, list_egg_logs
from homestead.insights._common import safe_iso_date, year_of
from shared.bridge import list_active_ledger_skus
from shared.tz import local_today


def compute_batch_benchmarks(schedules: list[dict], *, year: int | None) -> list[dict]:
    """Build Planned vs. Actual & FCR benchmark rows from computed batch schedules."""
    rows: list[dict] = []
    for s in schedules:
        b = s["batch"]
        if year is not None:
            s_yr = year_of(b.get("start_date"))
            p_yr = s["proc_date"].year if s.get("proc_date") else None
            if s_yr != year and p_yr != year:
                continue
        planned_feed = round(float(s["total_feed_cost_bags"] or 0.0), 2)
        actual_feed = round(float(s["logged_feed_cost"]), 2) if s.get("has_actual_feed") else None
        feed_var_pct = (
            round(((actual_feed - planned_feed) / planned_feed) * 100.0, 1)
            if (actual_feed is not None and planned_feed > 0)
            else None
        )
        sold_lbs = round(float(s.get("sold_lbs") or 0.0), 2)
        actual_sales_rev = round(float(s.get("actual_sales_revenue") or 0.0), 2)
        live_rev = round(float(s.get("live_sales_revenue") or 0.0), 2)
        meat_sales_rev = max(0.0, actual_sales_rev - live_rev)
        list_price = round(float(s.get("sale_price_per_lb") or 0.0), 2)
        realized_per_lb = round(meat_sales_rev / sold_lbs, 2) if sold_lbs > 0 else None
        price_vs_list_pct = (
            round(((realized_per_lb - list_price) / list_price) * 100.0, 1)
            if (realized_per_lb is not None and list_price > 0)
            else None
        )
        rows.append(
            {
                "id": int(b["id"]),
                "name": str(b["name"]),
                "species_display": format_species_display(b.get("species")),
                "start_date": str(b.get("start_date") or ""),
                "historic_incomplete": bool(s.get("historic_incomplete") or b.get("historic_incomplete")),
                "survival_pct": float(s.get("survival_pct") or 0.0),
                "surviving_quantity": int(s["surviving_quantity"]),
                "initial_quantity": int(s["initial_quantity"]),
                "harvested_head": int(s["harvested_head"]),
                "live_sold_head": int(s.get("live_sold_head") or 0),
                "harvest_target_head": int(s.get("harvest_target_head") or 0),
                "planned_feed_cost": planned_feed,
                "actual_feed_cost": actual_feed,
                "logged_feed_lbs": float(s.get("logged_feed_lbs") or 0.0),
                "planned_feed_lbs": round(float(s["starter_feed"] + s["grower_feed"]), 1),
                "feed_variance_pct": feed_var_pct,
                "actual_fcr": s.get("actual_fcr"),
                "actual_avg_yield": float(s.get("actual_avg_yield_per_head") or 0.0),
                "expected_yield": float(s.get("expected_yield_per_head") or 0.0),
                "reconciled_cost_per_lb": float(s.get("reconciled_cost_per_lb_meat") or 0.0),
                "planned_cost_per_lb": float(s.get("total_cost_per_lb_meat") or 0.0),
                "sold_lbs": sold_lbs,
                "list_price_per_lb": list_price,
                "realized_price_per_lb": realized_per_lb,
                "price_vs_list_pct": price_vs_list_pct,
                "actual_cash_profit": float(s.get("actual_cash_profit") or 0.0),
                "effective_freezer_cost_per_lb": s.get("effective_freezer_cost_per_lb"),
            }
        )
    rows.sort(key=lambda r: (r["start_date"], r["id"]), reverse=True)
    return rows


def compute_mortality_impact(
    schedules: list[dict], *, year: int | None, bag_weight: int
) -> dict:
    """Attribute acquisition + feed eaten prior to loss_date across early, mid, and late stages."""
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    stages = {
        "early": {"key": "early", "label": "Early (0–25% of grow)", "head": 0, "sunk_cost": 0.0, "sunk_feed_lbs": 0.0},
        "mid": {"key": "mid", "label": "Mid (26–65% of grow)", "head": 0, "sunk_cost": 0.0, "sunk_feed_lbs": 0.0},
        "late": {"key": "late", "label": "Late (>65% · peak cost)", "head": 0, "sunk_cost": 0.0, "sunk_feed_lbs": 0.0},
    }
    by_species: dict[str, dict] = {}
    by_reason: dict[str, dict] = {}
    events: list[dict] = []

    tot_head = 0
    tot_acq = 0.0
    tot_feed_lbs = 0.0
    tot_feed_cost = 0.0
    tot_sunk = 0.0
    tot_lost_rev = 0.0

    for s in schedules:
        b = s["batch"]
        if year is not None:
            s_yr = year_of(b.get("start_date"))
            p_yr = s["proc_date"].year if s.get("proc_date") else None
            if s_yr != year and p_yr != year:
                continue

        bid = int(b["id"])
        losses = list_batch_losses(bid)
        if not losses:
            continue

        proc_base = s["proc_base"]
        trans_dt = s["transition_date"]
        proc_dt = s["proc_date"]
        starter_days = max(0, (trans_dt - proc_base).days)
        grower_days = max(0, (proc_dt - trans_dt).days)
        total_grow_days = max(1, starter_days + grower_days)
        daily_st = float(s.get("daily_starter_per_head") or 0.0)
        daily_gr = float(s.get("daily_grower_per_head") or 0.0)

        logged_lbs = float(s.get("logged_feed_lbs") or 0.0)
        logged_cost = float(s.get("logged_feed_cost") or 0.0)
        if logged_lbs > 0 and logged_cost > 0:
            st_per_lb = gr_per_lb = logged_cost / logged_lbs
        else:
            st_per_lb = float(s.get("starter_bag_price") or 0.0) / safe_bw
            gr_per_lb = float(s.get("grower_bag_price") or 0.0) / safe_bw

        sp_disp = format_species_display(b.get("species"))
        sp_acc = by_species.setdefault(
            sp_disp,
            {
                "species": sp_disp,
                "initial_head": 0,
                "lost_head": 0,
                "sunk_acq_cost": 0.0,
                "sunk_feed_lbs": 0.0,
                "sunk_feed_cost": 0.0,
                "total_sunk_cost": 0.0,
                "lost_revenue": 0.0,
            },
        )
        sp_acc["initial_head"] += int(s.get("initial_quantity") or 0)

        for loss in losses:
            l_dt = safe_iso_date(loss.get("loss_date")) or proc_base
            cnt = max(1, int(loss.get("count") or 1))
            reason_raw = str(loss.get("reason") or "").strip() or "Unspecified"

            days_on_feed = max(0, min(total_grow_days, (l_dt - proc_base).days))
            st_eaten_days = max(0, min(starter_days, (l_dt - proc_base).days))
            gr_eaten_days = max(0, min(grower_days, (l_dt - trans_dt).days))

            sunk_st_lbs = cnt * st_eaten_days * daily_st
            sunk_gr_lbs = cnt * gr_eaten_days * daily_gr
            sunk_lbs = round(sunk_st_lbs + sunk_gr_lbs, 1)
            sunk_fc = round((sunk_st_lbs * st_per_lb) + (sunk_gr_lbs * gr_per_lb), 2)
            sunk_acq = round(cnt * float(s.get("unit_cost") or 0.0), 2)
            sunk_tot = round(sunk_acq + sunk_fc, 2)
            lost_rev = round(
                cnt * float(s.get("expected_yield_per_head") or 0.0) * float(s.get("sale_price_per_lb") or 0.0),
                2,
            )

            pct = days_on_feed / total_grow_days
            st_key = "early" if pct <= 0.25 else ("mid" if pct <= 0.65 else "late")
            stages[st_key]["head"] += cnt
            stages[st_key]["sunk_cost"] = round(stages[st_key]["sunk_cost"] + sunk_tot, 2)
            stages[st_key]["sunk_feed_lbs"] = round(stages[st_key]["sunk_feed_lbs"] + sunk_lbs, 1)

            sp_acc["lost_head"] += cnt
            sp_acc["sunk_acq_cost"] = round(sp_acc["sunk_acq_cost"] + sunk_acq, 2)
            sp_acc["sunk_feed_lbs"] = round(sp_acc["sunk_feed_lbs"] + sunk_lbs, 1)
            sp_acc["sunk_feed_cost"] = round(sp_acc["sunk_feed_cost"] + sunk_fc, 2)
            sp_acc["total_sunk_cost"] = round(sp_acc["total_sunk_cost"] + sunk_tot, 2)
            sp_acc["lost_revenue"] = round(sp_acc["lost_revenue"] + lost_rev, 2)

            rk = reason_raw.lower()
            rb = by_reason.setdefault(
                rk,
                {
                    "reason": reason_raw,
                    "head": 0,
                    "events": 0,
                    "sunk_feed_lbs": 0.0,
                    "total_sunk_cost": 0.0,
                },
            )
            rb["head"] += cnt
            rb["events"] += 1
            rb["sunk_feed_lbs"] = round(rb["sunk_feed_lbs"] + sunk_lbs, 1)
            rb["total_sunk_cost"] = round(rb["total_sunk_cost"] + sunk_tot, 2)

            events.append(
                {
                    "batch_id": bid,
                    "batch_name": str(b["name"]),
                    "species": sp_disp,
                    "loss_date": l_dt.isoformat(),
                    "count": cnt,
                    "reason": reason_raw,
                    "stage": st_key,
                    "days_in": days_on_feed,
                    "sunk_feed_lbs": sunk_lbs,
                    "sunk_acq_cost": sunk_acq,
                    "sunk_feed_cost": sunk_fc,
                    "total_sunk_cost": sunk_tot,
                    "cost_per_lost_head": round(sunk_tot / cnt, 2),
                }
            )

            tot_head += cnt
            tot_acq += sunk_acq
            tot_feed_lbs += sunk_lbs
            tot_feed_cost += sunk_fc
            tot_sunk += sunk_tot
            tot_lost_rev += lost_rev

    # Add mortality rate per species row
    species_rows = []
    for sp_row in by_species.values():
        ih = sp_row["initial_head"]
        sp_row["mortality_pct"] = round((sp_row["lost_head"] / ih) * 100.0, 1) if ih > 0 else 0.0
        sp_row["avg_sunk_per_head"] = round(sp_row["total_sunk_cost"] / sp_row["lost_head"], 2) if sp_row["lost_head"] > 0 else 0.0
        species_rows.append(sp_row)
    species_rows.sort(key=lambda r: -r["total_sunk_cost"])

    reason_rows = sorted(by_reason.values(), key=lambda r: -r["total_sunk_cost"])[:10]
    events.sort(key=lambda e: (-e["total_sunk_cost"], e["loss_date"]))

    return {
        "total_lost_head": tot_head,
        "total_sunk_acq_cost": round(tot_acq, 2),
        "total_sunk_feed_lbs": round(tot_feed_lbs, 1),
        "total_sunk_feed_cost": round(tot_feed_cost, 2),
        "total_sunk_cost": round(tot_sunk, 2),
        "total_lost_revenue": round(tot_lost_rev, 2),
        "avg_cost_per_loss": round(tot_sunk / tot_head, 2) if tot_head > 0 else 0.0,
        "stages": [stages["early"], stages["mid"], stages["late"]],
        "by_species": species_rows,
        "by_reason": reason_rows,
        "events": events[:12],
    }


def compute_freezer_value(
    user_id: int,
    schedules: list[dict],
    *,
    year: int | None,
    merchant_id: int | None,
    egg_cost_summary: dict | None = None,
) -> dict:
    """Summarize meat kept for home freezer + kitchen eggs, out-of-pocket cost, and retail value."""
    meat_rows: list[dict] = []
    tot_meat_lbs = 0.0
    tot_meat_retail = 0.0
    tot_meat_oop = 0.0

    for s in schedules:
        flbs = round(float(s.get("freezer_lbs") or 0.0), 2)
        if flbs <= 0:
            continue
        b = s["batch"]
        if year is not None:
            s_yr = year_of(b.get("start_date"))
            p_yr = s["proc_date"].year if s.get("proc_date") else None
            if s_yr != year and p_yr != year:
                continue
        sp_disp = format_species_display(b.get("species"))
        retail_val = round(float(s.get("imputed_freezer_value") or 0.0), 2)
        oop = round(float(s.get("net_cost_for_freezer") or 0.0), 2)
        eff_lb = s.get("effective_freezer_cost_per_lb")
        savings = round(retail_val - oop, 2)

        meat_rows.append(
            {
                "batch_id": int(b["id"]),
                "name": str(b["name"]),
                "species_display": sp_disp,
                "freezer_lbs": flbs,
                "sale_price_per_lb": round(float(s.get("sale_price_per_lb") or 0.0), 2),
                "retail_value": retail_val,
                "out_of_pocket": oop,
                "effective_per_lb": eff_lb,
                "savings": savings,
            }
        )
        tot_meat_lbs += flbs
        tot_meat_retail += retail_val
        tot_meat_oop += oop

    meat_rows.sort(key=lambda r: -r["retail_value"])

    # Kitchen / home-used eggs
    layer_cfg = get_layer_settings(user_id)
    sku_map = {s["id"]: s for s in list_active_ledger_skus(merchant_id)} if merchant_id is not None else {}
    avg_egg_feed_doz = (
        float(egg_cost_summary["avg_cost_per_dozen"])
        if (egg_cost_summary and egg_cost_summary.get("avg_cost_per_dozen") is not None)
        else 0.0
    )

    home_eggs_by_sp: dict[str, int] = {}
    for e in list_egg_logs(user_id, species="all", limit=5000):
        d = str(e.get("log_date") or "")[:10]
        if year is not None and year_of(d) != year:
            continue
        hu = max(0, int(e.get("home_used") or 0))
        if hu <= 0:
            continue
        sp = str(e.get("species") or "chicken").strip().lower()
        home_eggs_by_sp[sp] = home_eggs_by_sp.get(sp, 0) + hu

    egg_rows: list[dict] = []
    tot_home_eggs = 0
    tot_egg_retail = 0.0
    tot_egg_feed_cost = 0.0
    for sp, cnt in sorted(home_eggs_by_sp.items()):
        meta = (layer_cfg.get("species_meta") or {}).get(sp) or {}
        sp_label = str(meta.get("label") or sp.title())
        pack_size = max(1, int(meta.get("pack_size") or 12))
        pack_unit = str(meta.get("pack_unit") or "dz")
        sid = meta.get("ledger_sku_id")
        sku_info = sku_map.get(int(sid)) if sid else None
        if sku_info and int(sku_info.get("price_cents") or 0) > 0:
            pack_price = round(float(sku_info["price_cents"]) / 100.0, 2)
            price_is_est = False
        else:
            pack_price = round((6.0 / 12.0) * pack_size, 2)
            price_is_est = True
        packs = round(cnt / pack_size, 2)
        doz = cnt / 12.0
        retail_v = round(packs * pack_price, 2)
        feed_c = round(doz * avg_egg_feed_doz, 2) if avg_egg_feed_doz > 0 else 0.0
        egg_rows.append(
            {
                "species": sp_label,
                "home_eggs": cnt,
                "packs": round(packs, 1),
                "pack_unit": pack_unit,
                "pack_price": pack_price,
                "price_is_est": price_is_est,
                "retail_value": retail_v,
                "est_feed_cost": feed_c,
                "savings": round(retail_v - feed_c, 2),
            }
        )
        tot_home_eggs += cnt
        tot_egg_retail += retail_v
        tot_egg_feed_cost += feed_c

    tot_meat_lbs = round(tot_meat_lbs, 1)
    tot_retail = round(tot_meat_retail + tot_egg_retail, 2)
    tot_oop = round(tot_meat_oop + tot_egg_feed_cost, 2)
    blended_meat_lb = round(tot_meat_oop / tot_meat_lbs, 2) if tot_meat_lbs > 0 else None

    return {
        "total_meat_lbs": tot_meat_lbs,
        "total_meat_retail": round(tot_meat_retail, 2),
        "total_meat_oop": round(tot_meat_oop, 2),
        "blended_meat_per_lb": blended_meat_lb,
        "total_home_eggs": tot_home_eggs,
        "total_home_dozens": round(tot_home_eggs / 12.0, 1),
        "total_egg_retail": round(tot_egg_retail, 2),
        "total_retail_value": tot_retail,
        "total_out_of_pocket": tot_oop,
        "total_savings": round(tot_retail - tot_oop, 2),
        "meat_rows": meat_rows,
        "egg_rows": egg_rows,
    }


def _trailing_species_feed_per_lb(
    all_feed: list[dict], *, species_key: str, feed_group: str, fallback_bag_price: float, bag_weight: int
) -> tuple[float, bool]:
    cutoff_180 = (local_today() - timedelta(days=180)).isoformat()
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    exact = [
        r
        for r in all_feed
        if r["source"] == "batch"
        and r["species_key"] == species_key
        and r["feed_group"] == feed_group
        and r["weight_lbs"] > 0
    ]
    pool = exact
    if not pool:
        pool = [
            r
            for r in all_feed
            if r["feed_group"] == feed_group and r["weight_lbs"] > 0
        ]
    if pool:
        recent = [r for r in pool if r["date"] >= cutoff_180]
        sample = recent if recent else pool[-8:]
        w_lbs = sum(r["weight_lbs"] for r in sample)
        w_cost = sum(r["cost_total"] for r in sample)
        if w_lbs > 0:
            return round(w_cost / w_lbs, 4), True
    return round(float(fallback_bag_price or 0.0) / safe_bw, 4), False


def compute_price_recommender(
    user_id: int,
    schedules: list[dict],
    *,
    all_feed: list[dict],
    egg_cost_summary: dict | None,
    bag_weight: int,
    merchant_id: int | None,
) -> dict:
    """Recommend target $/lb sale prices per species using trailing feed cost, actual yield & survival."""
    safe_bw = max(1, int(bag_weight or DEFAULT_BAG_WEIGHT))
    catalog = get_species_catalog(user_id=user_id)

    # Deduplicate presets by display species (prefer preset matching completed batches or 'chicks' over 'eggs')
    by_disp: dict[str, list[tuple[str, dict]]] = {}
    for sp_key, cfg in catalog.items():
        by_disp.setdefault(format_species_display(sp_key), []).append((sp_key, cfg))

    rows: list[dict] = []
    for sp_disp, entries in sorted(by_disp.items()):
        chosen_key, chosen_cfg = sorted(
            entries,
            key=lambda kv: (0 if "chick" in kv[0] else (2 if "egg" in kv[0] else 1), kv[0]),
        )[0]

        completed = [
            s
            for s in schedules
            if not s.get("historic_incomplete")
            and format_species_display(s["batch"].get("species")) == sp_disp
            and int(s.get("harvested_head") or 0) > 0
        ]
        excluded_incomplete = sum(
            1
            for s in schedules
            if s.get("historic_incomplete")
            and format_species_display(s["batch"].get("species")) == sp_disp
        )

        st_per_lb, st_actual = _trailing_species_feed_per_lb(
            all_feed,
            species_key=sp_disp.lower(),
            feed_group="Starter",
            fallback_bag_price=float(chosen_cfg.get("starter_bag_price") or 0.0),
            bag_weight=safe_bw,
        )
        gr_per_lb, gr_actual = _trailing_species_feed_per_lb(
            all_feed,
            species_key=sp_disp.lower(),
            feed_group="Grower",
            fallback_bag_price=float(chosen_cfg.get("grower_bag_price") or 0.0),
            bag_weight=safe_bw,
        )

        has_actual_batches = len(completed) > 0
        if completed:
            tot_init = sum(int(s.get("initial_quantity") or 0) for s in completed)
            tot_surv = sum(int(s.get("surviving_quantity") or 0) for s in completed)
            survival_rate = max(0.25, min(1.0, tot_surv / tot_init)) if tot_init > 0 else 0.95
            tot_harv = sum(int(s.get("harvested_head") or 0) for s in completed)
            tot_lbs = sum(float(s.get("actual_dressed_lbs") or 0.0) for s in completed)
            avg_yield = round(tot_lbs / tot_harv, 2) if (tot_harv > 0 and tot_lbs > 0) else float(chosen_cfg.get("expected_yield_lbs") or 0.0)

            with_logged_feed = [s for s in completed if float(s.get("logged_feed_lbs") or 0.0) > 0]
            if with_logged_feed:
                lf_lbs = sum(float(s["logged_feed_lbs"]) for s in with_logged_feed)
                lf_harv = sum(int(s["harvested_head"]) for s in with_logged_feed)
                feed_per_harv = lf_lbs / lf_harv if lf_harv > 0 else 0.0
                preset_st = float(chosen_cfg.get("starter_feed_lbs") or 0.0)
                preset_gr = float(chosen_cfg.get("grower_feed_lbs") or 0.0)
                preset_tot = preset_st + preset_gr
                st_ratio = (preset_st / preset_tot) if preset_tot > 0 else 0.25
                feed_cost_per_head = feed_per_harv * ((st_ratio * st_per_lb) + ((1.0 - st_ratio) * gr_per_lb))
            else:
                st_f = float(chosen_cfg.get("starter_feed_lbs") or 0.0)
                gr_f = float(chosen_cfg.get("grower_feed_lbs") or 0.0)
                surv_mult = 1.0 / (0.5 + 0.5 * survival_rate)
                feed_cost_per_head = ((st_f * st_per_lb) + (gr_f * gr_per_lb)) * surv_mult

            non_cpb = [s for s in completed if not s["batch"].get("customer_pays_butcher")]
            if non_cpb:
                tot_proc = sum(float(s.get("reconciled_processing_cost") or 0.0) for s in non_cpb)
                tot_h_target = sum(int(s.get("harvest_target_head") or 0) for s in non_cpb)
                proc_per_head = (tot_proc / tot_h_target) if tot_h_target > 0 else float(chosen_cfg.get("processing_cost") or 0.0)
            else:
                proc_per_head = 0.0
        else:
            survival_rate = 0.95
            avg_yield = float(chosen_cfg.get("expected_yield_lbs") or 0.0)
            st_f = float(chosen_cfg.get("starter_feed_lbs") or 0.0)
            gr_f = float(chosen_cfg.get("grower_feed_lbs") or 0.0)
            feed_cost_per_head = (st_f * st_per_lb) + (gr_f * gr_per_lb)
            proc_per_head = float(chosen_cfg.get("processing_cost") or 0.0)

        unit_cost = float(chosen_cfg.get("unit_cost") or 0.0)
        acq_per_head = unit_cost / survival_rate
        cost_per_head = round(acq_per_head + feed_cost_per_head + proc_per_head, 2)
        breakeven_lb = round(cost_per_head / avg_yield, 2) if avg_yield > 0 else 0.0
        current_price = round(float(chosen_cfg.get("sale_price_per_lb") or 0.0), 2)
        current_margin_pct = (
            round(((current_price - breakeven_lb) / current_price) * 100.0, 1)
            if current_price > 0 and breakeven_lb > 0
            else None
        )

        has_actual_feed = st_actual or gr_actual
        if has_actual_batches and has_actual_feed:
            basis = "Actual"
        elif has_actual_batches or has_actual_feed:
            basis = "Blended"
        else:
            basis = "Preset"

        rows.append(
            {
                "species_key": chosen_key,
                "species_display": sp_disp,
                "basis": basis,
                "batch_count": len(completed),
                "excluded_incomplete": excluded_incomplete,
                "survival_pct": round(survival_rate * 100.0, 1),
                "avg_yield_lbs": round(avg_yield, 1),
                "feed_per_lb": round((st_per_lb + gr_per_lb) / 2.0, 3),
                "cost_per_head": cost_per_head,
                "breakeven_per_lb": breakeven_lb,
                "price_at_20": round(breakeven_lb / 0.80, 2) if breakeven_lb > 0 else 0.0,
                "price_at_35": round(breakeven_lb / 0.65, 2) if breakeven_lb > 0 else 0.0,
                "price_at_50": round(breakeven_lb / 0.50, 2) if breakeven_lb > 0 else 0.0,
                "current_price": current_price,
                "current_margin_pct": current_margin_pct,
                "under_margin": (
                    current_margin_pct is not None and current_margin_pct < 20.0
                ),
            }
        )

    # Optional Egg Dozen Pricing Row
    egg_row = None
    avg_egg_doz = (
        float(egg_cost_summary["avg_cost_per_dozen"])
        if (egg_cost_summary and egg_cost_summary.get("avg_cost_per_dozen") is not None)
        else None
    )
    if avg_egg_doz is not None and avg_egg_doz > 0:
        layer_cfg = get_layer_settings(user_id)
        ch_sid = (layer_cfg.get("species_meta") or {}).get("chicken", {}).get("ledger_sku_id")
        sku_price = None
        if ch_sid and merchant_id is not None:
            for sk in list_active_ledger_skus(merchant_id):
                if int(sk["id"]) == int(ch_sid):
                    sku_price = round(float(sk["price_cents"]) / 100.0, 2)
                    break
        cur_margin = (
            round(((sku_price - avg_egg_doz) / sku_price) * 100.0, 1)
            if (sku_price and sku_price > 0)
            else None
        )
        egg_row = {
            "breakeven_per_doz": round(avg_egg_doz, 2),
            "price_at_20": round(avg_egg_doz / 0.80, 2),
            "price_at_35": round(avg_egg_doz / 0.65, 2),
            "price_at_50": round(avg_egg_doz / 0.50, 2),
            "current_price": sku_price,
            "current_margin_pct": cur_margin,
        }

    return {"species_rows": rows, "egg_row": egg_row}
