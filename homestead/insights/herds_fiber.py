"""Perennial herd break-even costs, alpaca fleece aging curves, and mill yield benchmarks."""

from __future__ import annotations

from homestead.db.core import get_species_catalog
from homestead.db.fiber import (
    fiber_grade_label,
    list_fiber_mill_lots,
    list_fiber_shearings,
)
from homestead.db.herds import (
    herd_species_label,
    list_herd_animals,
    list_herd_feed_logs,
    list_herds,
)
from homestead.insights._common import safe_iso_date, year_of
from shared.tz import local_today


def _grade_index(raw_grade: str | None) -> int | None:
    clean = str(raw_grade or "").strip().lower()
    if clean.startswith("grade_") and clean[6:].isdigit():
        return int(clean[6:])
    return None


def _lot_date_str(lot: dict) -> str:
    return str(
        lot.get("received_date") or lot.get("sent_date") or str(lot.get("created_at") or "")[:10]
    )[:10]


def _herd_matches_species(herd_species: str, batch_species: str) -> bool:
    hs = str(herd_species or "").strip().lower()
    bs = str(batch_species or "").strip().lower()
    if hs == "pig":
        return any(k in bs for k in ("pig", "hog", "kunekune", "swine", "boar", "sow"))
    if hs == "goat":
        return "goat" in bs or "kid" in bs
    if hs == "sheep":
        return "sheep" in bs or "lamb" in bs
    if hs == "cattle":
        return any(k in bs for k in ("cattle", "beef", "cow", "steer", "calf"))
    return hs in bs


def compute_herds_and_fiber_insights(
    user_id: int,
    *,
    year: int | None,
    schedules: list[dict],
) -> dict:
    """Compute perennial breeding cost/offspring, alpaca all-in skein cost, aging curves, & mill yield."""
    uid = int(user_id)
    herds = list_herds(uid, include_inactive=True)
    herd_feed_logs = list_herd_feed_logs(uid, limit=5000)
    animals = list_herd_animals(uid, include_inactive=True)
    all_shearings = list_fiber_shearings(uid)
    all_lots = list_fiber_mill_lots(uid)
    catalog = get_species_catalog(user_id=uid)

    # Feed spend per herd in period (plus trailing 12m/all-time fallback for per-animal share)
    herd_spend_period: dict[int, float] = {}
    herd_spend_all: dict[int, float] = {}
    for fl in herd_feed_logs:
        hid = int(fl["herd_id"])
        cost = float(fl.get("cost_total") or 0.0)
        herd_spend_all[hid] = herd_spend_all.get(hid, 0.0) + cost
        if year is None or year_of(fl.get("feed_date")) == year:
            herd_spend_period[hid] = herd_spend_period.get(hid, 0.0) + cost

    breeding_herds = [
        h for h in herds if not (h.get("herd_type") == "fiber" or h.get("species") in ("alpaca", "sheep"))
    ]
    fiber_herds = [
        h for h in herds if (h.get("herd_type") == "fiber" or h.get("species") in ("alpaca", "sheep"))
    ]
    fiber_herd_ids = {int(h["id"]) for h in fiber_herds}

    breeding_by_sp_count: dict[str, int] = {}
    for bh in breeding_herds:
        sp_key = str(bh.get("species") or "pig")
        breeding_by_sp_count[sp_key] = breeding_by_sp_count.get(sp_key, 0) + 1

    # 1. Breeding Herd Offspring / Piglet Break-Even
    breeding_rows: list[dict] = []
    for h in breeding_herds:
        hid = int(h["id"])
        h_sp = str(h.get("species") or "pig")
        single_sp_herd = breeding_by_sp_count.get(h_sp, 0) == 1
        if year is not None:
            feed_spend = round(herd_spend_period.get(hid, 0.0), 2)
            window_lbl = str(year)
        elif float(h.get("trailing_12m_cost") or 0.0) > 0:
            feed_spend = round(float(h["trailing_12m_cost"]), 2)
            window_lbl = "Trailing 12m"
        else:
            feed_spend = round(herd_spend_all.get(hid, 0.0), 2)
            window_lbl = "All time"

        def _matches_herd(sched: dict, *, target_hid: int = hid, target_sp: str = h_sp, allow_fallback: bool = single_sp_herd) -> bool:
            batch = sched["batch"]
            src_hid = batch.get("source_herd_id")
            if src_hid is not None:
                return int(src_hid) == target_hid
            return (
                allow_fallback
                and sched.get("lifecycle_type") == "mammal_breeding"
                and _herd_matches_species(target_sp, batch.get("species") or "")
            )

        def _in_year(sched: dict) -> bool:
            if year is None:
                return True
            if year_of(sched["batch"].get("start_date")) == year:
                return True
            return bool(sched.get("birth_end") and sched["birth_end"].year == year)

        all_time_litters = [s for s in schedules if _matches_herd(s)]
        matching_litters = all_time_litters if year is None else [s for s in all_time_litters if _in_year(s)]

        litters_cnt = len(matching_litters)
        offspring_started = sum(int(s.get("initial_quantity") or 0) for s in matching_litters)
        offspring_surviving = sum(int(s.get("surviving_quantity") or 0) for s in matching_litters)

        all_time_litters_cnt = len(all_time_litters)
        all_time_started = sum(int(s.get("initial_quantity") or 0) for s in all_time_litters)
        all_time_surviving = sum(int(s.get("surviving_quantity") or 0) for s in all_time_litters)
        all_time_feed_spend = round(herd_spend_all.get(hid, 0.0), 2)

        eff_head = max(0, int(h.get("effective_head_count") or 0))
        feed_per_breeder = round(feed_spend / eff_head, 2) if eff_head > 0 else None
        cost_per_started = round(feed_spend / offspring_started, 2) if offspring_started > 0 else None
        cost_per_surv = round(feed_spend / offspring_surviving, 2) if offspring_surviving > 0 else None
        all_time_cost_per_started = (
            round(all_time_feed_spend / all_time_started, 2) if all_time_started > 0 else None
        )

        preset_feeder_cost = None
        for sp_k, cfg in catalog.items():
            if _herd_matches_species(h_sp, sp_k) and float(cfg.get("unit_cost") or 0.0) > 0:
                preset_feeder_cost = round(float(cfg["unit_cost"]), 2)
                break
        savings_per_head = (
            round(preset_feeder_cost - cost_per_started, 2)
            if (preset_feeder_cost is not None and cost_per_started is not None)
            else None
        )
        all_time_savings_per_head = (
            round(preset_feeder_cost - all_time_cost_per_started, 2)
            if (preset_feeder_cost is not None and all_time_cost_per_started is not None)
            else None
        )

        breeding_rows.append(
            {
                "id": hid,
                "name": str(h["name"]),
                "species_label": herd_species_label(h_sp),
                "head_count": eff_head,
                "window_label": window_lbl,
                "feed_spend": feed_spend,
                "feed_per_breeder": feed_per_breeder,
                "litters_count": litters_cnt,
                "offspring_started": offspring_started,
                "offspring_surviving": offspring_surviving,
                "cost_per_started": cost_per_started,
                "cost_per_surviving": cost_per_surv,
                "all_time_litters_count": all_time_litters_cnt,
                "all_time_offspring_started": all_time_started,
                "all_time_offspring_surviving": all_time_surviving,
                "all_time_feed_spend": all_time_feed_spend,
                "all_time_cost_per_started": all_time_cost_per_started,
                "all_time_savings_per_head": all_time_savings_per_head,
                "preset_feeder_cost": preset_feeder_cost,
                "savings_per_head": savings_per_head,
            }
        )

    # 2. Alpaca & Fiber All-In Skein / Output Cost
    yr_fiber_feed = round(sum(herd_spend_period.get(hid, 0.0) for hid in fiber_herd_ids), 2)
    yr_shearings = [
        sh
        for sh in all_shearings
        if int(sh["herd_id"]) in fiber_herd_ids and (year is None or year_of(sh.get("shear_date")) == year)
    ]
    yr_shearing_fees = round(sum(float(sh.get("shearing_fee") or 0.0) for sh in yr_shearings), 2)
    yr_raw_clipped_lbs = round(sum(float(sh.get("total_lbs") or 0.0) for sh in yr_shearings), 2)

    yr_lots = [
        lot
        for lot in all_lots
        if int(lot["herd_id"]) in fiber_herd_ids
        and (year is None or year_of(_lot_date_str(lot)) == year)
    ]
    yr_mill_fees = round(sum(float(lot.get("total_mill_cost") or 0.0) for lot in yr_lots), 2)
    yr_direct_cogs = round(yr_shearing_fees + yr_mill_fees, 2)
    yr_all_in_cost = round(yr_fiber_feed + yr_direct_cogs, 2)

    yr_output_units = 0.0
    yr_finished_oz = 0.0
    sku_rev_weighted = 0.0
    sku_units_weighted = 0.0
    for lot in yr_lots:
        for out_item in lot.get("outputs") or []:
            qty = float(out_item.get("quantity") or 0.0)
            oz = float(out_item.get("finished_weight_oz") or 0.0)
            yr_output_units += qty
            yr_finished_oz += oz
            if out_item.get("sku_price_dollars") is not None and qty > 0:
                sku_rev_weighted += float(out_item["sku_price_dollars"]) * qty
                sku_units_weighted += qty

    yr_output_units = round(yr_output_units, 1)
    yr_finished_oz = round(yr_finished_oz, 1)
    direct_per_unit = round(yr_direct_cogs / yr_output_units, 2) if yr_output_units > 0 else None
    all_in_per_unit = round(yr_all_in_cost / yr_output_units, 2) if yr_output_units > 0 else None
    direct_per_oz = round(yr_direct_cogs / yr_finished_oz, 2) if yr_finished_oz > 0 else None
    all_in_per_oz = round(yr_all_in_cost / yr_finished_oz, 2) if yr_finished_oz > 0 else None
    avg_retail_unit = round(sku_rev_weighted / sku_units_weighted, 2) if sku_units_weighted > 0 else None

    fiber_summary = {
        "has_fiber": bool(fiber_herds or all_shearings or all_lots),
        "fiber_herd_count": len(fiber_herds),
        "feed_spend": yr_fiber_feed,
        "shearing_fees": yr_shearing_fees,
        "mill_fees": yr_mill_fees,
        "direct_cogs": yr_direct_cogs,
        "all_in_cost": yr_all_in_cost,
        "raw_clipped_lbs": yr_raw_clipped_lbs,
        "lot_count": len(yr_lots),
        "all_time_lot_count": len(all_lots),
        "output_units": yr_output_units,
        "finished_oz": yr_finished_oz,
        "direct_per_unit": direct_per_unit,
        "all_in_per_unit": all_in_per_unit,
        "direct_per_oz": direct_per_oz,
        "all_in_per_oz": all_in_per_oz,
        "avg_retail_per_unit": avg_retail_unit,
        "direct_margin_per_unit": (
            round(avg_retail_unit - direct_per_unit, 2)
            if (avg_retail_unit is not None and direct_per_unit is not None)
            else None
        ),
        "all_in_margin_per_unit": (
            round(avg_retail_unit - all_in_per_unit, 2)
            if (avg_retail_unit is not None and all_in_per_unit is not None)
            else None
        ),
    }

    # 3. Per-Alpaca Fleece Yield & Micron Grade Aging Curve (all years chronologically)
    herd_by_id = {int(h["id"]): h for h in herds}
    shearings_by_animal: dict[int, list[dict]] = {}
    for sh in all_shearings:
        aid = sh.get("animal_id")
        if aid:
            shearings_by_animal.setdefault(int(aid), []).append(sh)

    cur_yr = local_today().year
    alpaca_profiles: list[dict] = []
    for anm in animals:
        hid = int(anm["herd_id"])
        if hid not in fiber_herd_ids:
            continue
        aid = int(anm["id"])
        sh_list = sorted(
            shearings_by_animal.get(aid, []),
            key=lambda s: (str(s.get("shear_date") or ""), int(s["id"])),
        )
        herd_obj = herd_by_id.get(hid, {})
        eff_hd = max(1, int(herd_obj.get("effective_head_count") or 1))
        if year is not None and herd_spend_period.get(hid, 0.0) > 0:
            annual_feed_basis = herd_spend_period[hid]
        elif float(herd_obj.get("trailing_12m_cost") or 0.0) > 0:
            annual_feed_basis = float(herd_obj["trailing_12m_cost"])
        else:
            annual_feed_basis = herd_spend_all.get(hid, 0.0)
        est_feed_share = round(annual_feed_basis / eff_hd, 2)

        tot_lbs_sum = sum(float(s.get("total_lbs") or 0.0) for s in sh_list)
        prime_lbs_sum = sum(float(s.get("prime_lbs") or 0.0) for s in sh_list)
        sh_cnt = len(sh_list)
        avg_total = round(tot_lbs_sum / sh_cnt, 2) if sh_cnt > 0 else 0.0
        avg_prime = round(prime_lbs_sum / sh_cnt, 2) if sh_cnt > 0 else 0.0
        prime_pct = round((prime_lbs_sum / tot_lbs_sum) * 100.0, 0) if tot_lbs_sum > 0 else 0.0

        grade_history: list[dict] = []
        graded_indices: list[int] = []
        for s in sh_list:
            g_lbl = str(s.get("fiber_grade_label") or "").strip()
            g_idx = _grade_index(s.get("fiber_grade"))
            s_yr = str(s.get("shear_date") or "")[:4]
            if g_idx is not None:
                graded_indices.append(g_idx)
            grade_history.append(
                {
                    "year": s_yr,
                    "grade_label": g_lbl,
                    "prime_lbs": round(float(s.get("prime_lbs") or 0.0), 2),
                    "total_lbs": round(float(s.get("total_lbs") or 0.0), 2),
                }
            )

        if len(graded_indices) >= 2:
            diff_g = graded_indices[-1] - graded_indices[0]
            grade_trend = "coarsening" if diff_g > 0 else ("finer" if diff_g < 0 else "stable")
        elif graded_indices:
            grade_trend = "single"
        else:
            grade_trend = "ungraded"

        latest_sh = sh_list[-1] if sh_list else None
        birth_yr = int(anm["birth_year"]) if anm.get("birth_year") else None
        age_yrs = max(0, cur_yr - birth_yr) if birth_yr else None
        feed_per_prime_lb = round(est_feed_share / avg_prime, 2) if (est_feed_share > 0 and avg_prime > 0) else None

        alpaca_profiles.append(
            {
                "animal_id": aid,
                "herd_id": hid,
                "herd_name": str(herd_obj.get("name") or ""),
                "name": str(anm["name"]),
                "active": bool(anm.get("active", 1)),
                "sex_role": str(anm.get("sex_role") or ""),
                "age_years": age_yrs,
                "color": str(anm.get("color") or ""),
                "color_code": str(anm.get("color_code") or ""),
                "fleece_factor_labels": list(anm.get("fleece_factor_labels") or []),
                "shearings_count": sh_cnt,
                "avg_total_lbs": avg_total,
                "avg_prime_lbs": avg_prime,
                "prime_pct": prime_pct,
                "latest_lbs": round(float(latest_sh["total_lbs"]), 2) if latest_sh else None,
                "latest_date": str(latest_sh["shear_date"]) if latest_sh else "",
                "current_grade": (
                    str(latest_sh["fiber_grade_label"])
                    if (latest_sh and latest_sh.get("fiber_grade_label"))
                    else str(anm.get("fiber_grade_label") or "")
                ),
                "grade_history": grade_history,
                "grade_trend": grade_trend,
                "est_feed_share": est_feed_share,
                "feed_per_prime_lb": feed_per_prime_lb,
            }
        )
    alpaca_profiles.sort(key=lambda a: (-a["avg_prime_lbs"], -a["avg_total_lbs"], a["name"].lower()))

    # 4. Mill Yield % & Turnaround Benchmarks
    def _aggregate_lots(lots_subset: list[dict], key_fn) -> list[dict]:
        buckets: dict[str, dict] = {}
        for lot in lots_subset:
            raw_lbs = float(lot.get("total_raw_lbs") or 0.0)
            fin_oz = float(lot.get("total_finished_oz") or 0.0)
            if raw_lbs <= 0 and fin_oz <= 0:
                continue
            grp = str(key_fn(lot) or "Unspecified").strip() or "Unspecified"
            b = buckets.setdefault(
                grp,
                {
                    "label": grp,
                    "lot_count": 0,
                    "raw_lbs": 0.0,
                    "finished_oz": 0.0,
                    "mill_cost": 0.0,
                    "turn_days": [],
                },
            )
            b["lot_count"] += 1
            b["raw_lbs"] += raw_lbs
            b["finished_oz"] += fin_oz
            b["mill_cost"] += float(lot.get("total_mill_cost") or 0.0)
            s_dt = safe_iso_date(lot.get("sent_date"))
            r_dt = safe_iso_date(lot.get("received_date"))
            if s_dt and r_dt and r_dt >= s_dt:
                b["turn_days"].append((r_dt - s_dt).days)

        out: list[dict] = []
        for b in buckets.values():
            fin_lbs = b["finished_oz"] / 16.0
            yield_pct = round((fin_lbs / b["raw_lbs"]) * 100.0, 1) if (b["raw_lbs"] > 0 and b["finished_oz"] > 0) else None
            avg_turn = round(sum(b["turn_days"]) / len(b["turn_days"])) if b["turn_days"] else None
            out.append(
                {
                    "label": b["label"],
                    "lot_count": b["lot_count"],
                    "raw_lbs": round(b["raw_lbs"], 1),
                    "finished_oz": round(b["finished_oz"], 1),
                    "yield_pct": yield_pct,
                    "mill_cost_per_raw_lb": round(b["mill_cost"] / b["raw_lbs"], 2) if b["raw_lbs"] > 0 else None,
                    "mill_cost_per_fin_oz": round(b["mill_cost"] / b["finished_oz"], 2) if b["finished_oz"] > 0 else None,
                    "avg_turnaround_days": avg_turn,
                }
            )
        out.sort(key=lambda r: (-r["raw_lbs"], r["label"].lower()))
        return out

    def _fleece_kind(lot: dict) -> str:
        inps = lot.get("inputs") or []
        if not inps:
            return "Unspecified"
        has_suri = any(inp.get("is_suri") for inp in inps)
        has_non = any(not inp.get("is_suri") for inp in inps)
        if has_suri and has_non:
            return "Mixed (Suri + Huacaya)"
        return "Suri" if has_suri else "Huacaya"

    # Prefer year-filtered lots when present; show clear indicator
    lots_for_bench = [lot for lot in yr_lots if float(lot.get("total_raw_lbs") or 0.0) > 0]
    mill_benchmarks = {
        "by_mill": _aggregate_lots(lots_for_bench, lambda l: l.get("mill_name") or "Unspecified Mill"),
        "by_color": _aggregate_lots(lots_for_bench, lambda l: l.get("color_group") or "Mixed / Unspecified"),
        "by_fleece_type": _aggregate_lots(lots_for_bench, _fleece_kind),
    }

    # 5. Per-Breeder (Sow & Boar) Productivity Scorecard across all linked litters
    herds_by_id = {int(h["id"]): h for h in herds}
    animals_by_id = {int(a["id"]): a for a in animals}
    retained_by_parent: dict[int, set[int]] = {}
    promoted_by_batch: dict[int, set[int]] = {}
    for off in animals:
        off_id_raw = off.get("id")
        if not off_id_raw:
            continue
        off_id = int(off_id_raw)
        for p_raw in (off.get("dam_animal_id"), off.get("sire_animal_id")):
            if p_raw:
                retained_by_parent.setdefault(int(p_raw), set()).add(off_id)
        src_bid = off.get("source_batch_id")
        if src_bid:
            promoted_by_batch.setdefault(int(src_bid), set()).add(off_id)

    breeder_acc: dict[int, dict] = {}
    for s in schedules:
        b = s["batch"]
        init_q = int(s.get("initial_quantity") or 0)
        surv_q = int(s.get("surviving_quantity") or 0)
        rev = float(s.get("actual_sales_revenue") or 0.0)
        is_inc = bool(b.get("historic_incomplete"))
        harv_hd = int(s.get("harvested_head") or 0)
        dressed = float(s.get("actual_dressed_lbs") or 0.0)
        fcr_raw = s.get("actual_fcr")
        fcr_val = float(fcr_raw) if (fcr_raw is not None and fcr_raw != "") else None
        for aid_raw, role_lbl in ((b.get("dam_animal_id"), "Dam"), (b.get("sire_animal_id"), "Sire")):
            if not aid_raw:
                continue
            aid = int(aid_raw)
            anm = animals_by_id.get(aid)
            if not anm:
                continue
            acc = breeder_acc.setdefault(
                aid,
                {
                    "litters_count": 0,
                    "offspring_started": 0,
                    "offspring_surviving": 0,
                    "revenue_total": 0.0,
                    "complete_init": 0,
                    "complete_surv": 0,
                    "harv_head_total": 0,
                    "dressed_lbs_total": 0.0,
                    "fcr_values": [],
                    "roles": set(),
                    "litters": [],
                },
            )
            acc["litters_count"] += 1
            acc["offspring_started"] += init_q
            acc["offspring_surviving"] += surv_q
            acc["revenue_total"] += rev
            acc["roles"].add(role_lbl)
            acc["litters"].append(
                {
                    "id": int(b["id"]),
                    "name": str(b.get("name") or ""),
                    "start_date": str(b.get("start_date") or ""),
                }
            )
            if not is_inc:
                acc["complete_init"] += init_q
                acc["complete_surv"] += surv_q
                if harv_hd > 0 and dressed > 0:
                    acc["harv_head_total"] += harv_hd
                    acc["dressed_lbs_total"] += dressed
                if harv_hd > 0 and fcr_val is not None and fcr_val > 0:
                    acc["fcr_values"].append(fcr_val)

    breeder_scorecard: list[dict] = []
    for aid, acc in breeder_acc.items():
        anm = animals_by_id[aid]
        hid = int(anm["herd_id"])
        herd = herds_by_id.get(hid, {})
        l_cnt = acc["litters_count"]
        c_init = acc["complete_init"]
        h_cnt = acc["harv_head_total"]
        fcr_vals = acc["fcr_values"]
        avg_fcr = round(sum(fcr_vals) / len(fcr_vals), 2) if fcr_vals else None
        retained_ids = set(retained_by_parent.get(aid, ()))
        for lit in acc["litters"]:
            retained_ids.update(promoted_by_batch.get(lit["id"], ()))
        roles_sorted = sorted(acc["roles"])
        litters_sorted = sorted(
            acc["litters"], key=lambda x: (x["start_date"], x["id"]), reverse=True
        )
        breeder_scorecard.append(
            {
                "animal_id": aid,
                "herd_id": hid,
                "herd_name": str(herd.get("name") or f"Herd #{hid}"),
                "name": str(anm.get("name") or f"Animal #{aid}"),
                "active": bool(anm.get("active", 1)),
                "role_label": str(anm.get("sex_role") or " / ".join(roles_sorted)),
                "primary_role": "Dam" if "Dam" in acc["roles"] else "Sire",
                "litters_count": l_cnt,
                "offspring_started": acc["offspring_started"],
                "offspring_surviving": acc["offspring_surviving"],
                "retained_offspring_count": len(retained_ids),
                "avg_litter_size": round(acc["offspring_started"] / l_cnt, 1) if l_cnt > 0 else 0.0,
                "survival_pct": round((acc["complete_surv"] / c_init) * 100.0, 1) if c_init > 0 else None,
                "avg_dressed_lbs": round(acc["dressed_lbs_total"] / h_cnt, 1) if h_cnt > 0 else None,
                "avg_fcr": avg_fcr,
                "revenue_total": round(acc["revenue_total"], 2),
                "litters": litters_sorted,
            }
        )
    breeder_scorecard.sort(
        key=lambda r: (-r["litters_count"], -r["offspring_started"], r["name"].lower())
    )

    return {
        "breeding_herds": breeding_rows,
        "breeder_scorecard": breeder_scorecard,
        "fiber_summary": fiber_summary,
        "alpaca_profiles": alpaca_profiles,
        "mill_benchmarks": mill_benchmarks,
    }
