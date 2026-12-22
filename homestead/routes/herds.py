"""Perennial herds management (breeding pigs, fiber alpacas), named animals, and feed logs."""

import json
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from homestead.db.core import get_bag_weight
from homestead.db.expenses import get_google_drive_connection
from homestead.db.fiber import (
    ALPACA_ANIMAL_FACTORS,
    ALPACA_FACTOR_HINTS,
    ALPACA_FIBER_GRADES,
    ALPACA_FLEECE_COLORS,
    ALPACA_SHEARING_FACTORS,
    FIBER_OUTPUT_UNITS,
    FIBER_PRODUCT_TYPES,
    MILL_LOT_STATUSES,
    add_fiber_lot_output,
    add_fiber_shearing,
    compute_fiber_dashboard,
    delete_fiber_lot_output,
    delete_fiber_mill_lot,
    delete_fiber_shearing,
    list_fiber_shearings,
    save_fiber_mill_lot,
    sync_fiber_output_to_ledger,
)
from homestead.db.health import (
    DEFAULT_GESTATION_DAYS,
    HEALTH_EVENT_TYPES,
    get_herd_withdrawal_status,
    list_health_events,
)
from homestead.db.herds import (
    ANIMAL_PURPOSES,
    ANIMAL_PURPOSE_LABELS,
    HERD_FEED_CATEGORIES,
    HERD_FEED_UNITS,
    HERD_SPECIES,
    HERD_TYPES,
    classify_animal_role,
    delete_herd,
    delete_herd_animal,
    delete_herd_feed_log,
    get_herd,
    list_herd_animals,
    list_herd_feed_logs,
    list_herds,
    save_herd,
    save_herd_animal,
    toggle_herd_animal_active,
    update_batch_lineage,
)
from homestead.insights.pedigree import (
    build_pedigree_tree,
    check_common_ancestors,
    compute_genetics_scorecard,
    list_animal_offspring,
)
from homestead.scheduling import get_batch_status_badge
from homestead.web import _render, _resolve_receipt_attachment, _schedules_for_user, current_user
from shared.tz import local_today_iso

router = APIRouter()


def _parse_float(raw: object, default: float = 0.0) -> float:
    try:
        val = str(raw if raw is not None else "").strip()
        return float(val) if val else default
    except (TypeError, ValueError):
        return default


def _require_herd_manage(user: dict) -> None:
    if (user.get("role") or "owner") not in ("owner", "manager"):
        raise HTTPException(
            status_code=403, detail="Only owners and managers can modify herds."
        )


def _herd_redirect(
    herd_id: int | str | None, msg: str, tab: str = ""
) -> RedirectResponse:
    hid = str(herd_id or "").strip()
    hq = f"herd_id={quote_plus(hid)}&" if hid else ""
    tq = f"tab={quote_plus(tab)}&" if tab else ""
    return RedirectResponse(f"/herds?{hq}{tq}msg={quote_plus(msg)}", status_code=303)


@router.get("/herds")
def herds_page(
    request: Request,
    herd_id: str = "",
    tab: str = "overview",
    focus_animal: str = "",
    pair_dam: str = "",
    pair_sire: str = "",
    msg: str = "",
    user: dict = Depends(current_user),
):
    uid = user["id"]
    herds = list_herds(uid, include_inactive=True)
    herds_by_id = {int(h["id"]): h for h in herds}
    selected_herd = None
    if herd_id.strip().isdigit():
        wanted = int(herd_id.strip())
        selected_herd = herds_by_id.get(wanted)
    if selected_herd is None and herds:
        selected_herd = next((h for h in herds if h["active"]), herds[0])

    is_fiber_herd = bool(
        selected_herd
        and (
            selected_herd.get("herd_type") == "fiber"
            or selected_herd.get("species") in ("alpaca", "sheep")
        )
    )
    is_alpaca_herd = bool(selected_herd and selected_herd.get("species") == "alpaca")
    allowed_tabs = (
        ("overview", "pedigree", "health", "shearing", "mill")
        if is_fiber_herd
        else ("overview", "pedigree", "health")
    )
    clean_tab = tab if tab in allowed_tabs else "overview"

    all_user_animals = list_herd_animals(uid, include_inactive=True)
    for a in all_user_animals:
        ah = herds_by_id.get(int(a["herd_id"])) if a.get("herd_id") else None
        a["herd_name"] = str(ah.get("name") or "") if ah else ""
    animals = (
        [a for a in all_user_animals if int(a["herd_id"]) == int(selected_herd["id"])]
        if selected_herd
        else []
    )
    feed_logs = (
        list_herd_feed_logs(uid, herd_id=int(selected_herd["id"]), limit=100)
        if selected_herd
        else []
    )
    fiber_dash = (
        compute_fiber_dashboard(
            uid,
            int(selected_herd["id"]),
            merchant_id=user.get("merchant_id"),
        )
        if is_fiber_herd and selected_herd
        else None
    )
    can_manage = (user.get("role") or "owner") in ("owner", "manager")

    health_events = (
        list_health_events(uid, herd_id=int(selected_herd["id"]))
        if selected_herd
        else []
    )
    herd_withdrawal = (
        get_herd_withdrawal_status(uid, int(selected_herd["id"]))
        if selected_herd
        else {
            "has_active_hold": False,
            "clear_date": "",
            "days_remaining": 0,
            "summary_titles": "",
            "active_events": [],
        }
    )
    default_herd_gestation = (
        DEFAULT_GESTATION_DAYS.get(str(selected_herd.get("species") or "").lower(), 0)
        if selected_herd
        else 0
    )

    all_schedules = _schedules_for_user(uid, include_archived=True) if selected_herd else []

    linked_batches: list[dict] = []
    linkable_batches: list[dict] = []
    animal_litters: dict[int, list[dict]] = {}
    dam_options: list[dict] = []
    sire_options: list[dict] = []
    all_dam_options: list[dict] = []
    all_sire_options: list[dict] = []
    other_herd_animals: list[dict] = []

    focused_animal: dict | None = None
    pedigree_tree: dict | None = None
    focused_offspring: dict = {"named_offspring": [], "batches": []}
    pair_dam_id: int | None = None
    pair_sire_id: int | None = None
    pairing_check: dict | None = None
    genetics_report: dict = {"bloodlines": [], "pairings": []}
    herd_bloodlines: list[dict] = []
    herd_pairings: list[dict] = []

    if selected_herd:
        sh_id = int(selected_herd["id"])
        sh_sp = str(selected_herd.get("species") or "").lower()
        anm_by_id = {int(a["id"]): a for a in animals}
        for a in animals:
            a_view = {**a, "role_kind": classify_animal_role(a.get("sex_role"))}
            dam_options.append(a_view)
            sire_options.append(a_view)
        dam_options.sort(key=lambda a: (0 if a["role_kind"] == "dam" else 1, 0 if a["active"] else 1, a["name"].lower()))
        sire_options.sort(key=lambda a: (0 if a["role_kind"] == "sire" else 1, 0 if a["active"] else 1, a["name"].lower()))

        for a in all_user_animals:
            a_view = {**a, "role_kind": classify_animal_role(a.get("sex_role"))}
            all_dam_options.append(a_view)
            all_sire_options.append(a_view)
            if int(a["herd_id"]) != sh_id:
                other_herd_animals.append(a)
        all_dam_options.sort(
            key=lambda a: (
                0 if a["role_kind"] == "dam" else 1,
                0 if int(a["herd_id"]) == sh_id else 1,
                0 if a["active"] else 1,
                a["name"].lower(),
            )
        )
        all_sire_options.sort(
            key=lambda a: (
                0 if a["role_kind"] == "sire" else 1,
                0 if int(a["herd_id"]) == sh_id else 1,
                0 if a["active"] else 1,
                a["name"].lower(),
            )
        )
        other_herd_animals.sort(key=lambda a: (a.get("herd_name", "").lower(), 0 if a["active"] else 1, a["name"].lower()))

        for s in all_schedules:
            b = s["batch"]
            bid = int(b["id"])
            if b.get("source_herd_id") == sh_id:
                dam_id = int(b["dam_animal_id"]) if b.get("dam_animal_id") else None
                sire_id = int(b["sire_animal_id"]) if b.get("sire_animal_id") else None
                dam_nm = anm_by_id.get(dam_id, {}).get("name", "") if dam_id else ""
                sire_nm = anm_by_id.get(sire_id, {}).get("name", "") if sire_id else ""
                linked_batches.append(
                    {
                        "id": bid,
                        "name": str(b["name"]),
                        "start_date": str(b.get("start_date") or ""),
                        "species": str(b.get("species") or ""),
                        "active": bool(b.get("active", 1)),
                        "historic_incomplete": bool(b.get("historic_incomplete")),
                        "status_badge": get_batch_status_badge(s),
                        "initial_quantity": int(s["initial_quantity"]),
                        "surviving_quantity": int(s["surviving_quantity"]),
                        "harvested_head": int(s["harvested_head"]),
                        "actual_sales_revenue": round(float(s.get("actual_sales_revenue") or 0.0), 2),
                        "dam_animal_id": dam_id,
                        "sire_animal_id": sire_id,
                        "dam_name": dam_nm,
                        "sire_name": sire_nm,
                    }
                )
                for aid_val, role_lbl in ((dam_id, "Dam"), (sire_id, "Sire")):
                    if aid_val:
                        animal_litters.setdefault(aid_val, []).append(
                            {
                                "id": bid,
                                "name": str(b["name"]),
                                "start_date": str(b.get("start_date") or ""),
                                "role": role_lbl,
                                "initial_quantity": int(s["initial_quantity"]),
                                "surviving_quantity": int(s["surviving_quantity"]),
                                "survival_pct": float(s.get("survival_pct") or 0.0),
                            }
                        )
            else:
                b_sp = str(b.get("species") or "").lower()
                sp_match = (sh_sp == "pig" and any(k in b_sp for k in ("pig", "hog", "kunekune", "swine"))) or (sh_sp in b_sp)
                linkable_batches.append(
                    {
                        "id": bid,
                        "name": str(b["name"]),
                        "start_date": str(b.get("start_date") or ""),
                        "species": str(b.get("species") or ""),
                        "current_herd_id": b.get("source_herd_id"),
                        "sp_match": sp_match,
                    }
                )
        linked_batches.sort(key=lambda x: (x["start_date"], x["id"]), reverse=True)
        linkable_batches.sort(
            key=lambda x: (
                0 if (x["sp_match"] and not x["current_herd_id"]) else (1 if x["sp_match"] else 2),
                x["start_date"],
                x["id"],
            ),
            reverse=False,
        )
        # Put newest matching dates first within each priority tier
        linkable_batches.sort(key=lambda x: x["start_date"], reverse=True)
        linkable_batches.sort(
            key=lambda x: 0 if (x["sp_match"] and not x["current_herd_id"]) else (1 if x["sp_match"] else 2)
        )

        if clean_tab == "pedigree":
            if focus_animal.strip().isdigit():
                wanted_aid = int(focus_animal.strip())
                focused_animal = next((a for a in all_user_animals if int(a["id"]) == wanted_aid), None)
            if focused_animal is None and animals:
                focused_animal = animals[0]
            if focused_animal is not None:
                faid = int(focused_animal["id"])
                pedigree_tree = build_pedigree_tree(
                    all_user_animals, faid, herds_by_id=herds_by_id, max_depth=3
                )
                focused_offspring = list_animal_offspring(
                    all_user_animals, all_schedules, faid, herds_by_id=herds_by_id
                )

            pair_dam_id = int(pair_dam.strip()) if pair_dam.strip().isdigit() else None
            pair_sire_id = int(pair_sire.strip()) if pair_sire.strip().isdigit() else None
            if pair_dam_id is None and pair_sire_id is None:
                default_dam = next(
                    (a for a in dam_options if a["active"] and a["role_kind"] == "dam"), None
                )
                default_sire = next(
                    (a for a in sire_options if a["active"] and a["role_kind"] == "sire"), None
                )
                if default_dam and default_sire and int(default_dam["id"]) != int(default_sire["id"]):
                    pair_dam_id = int(default_dam["id"])
                    pair_sire_id = int(default_sire["id"])
            if pair_dam_id is not None and pair_sire_id is not None:
                pairing_check = check_common_ancestors(all_user_animals, pair_dam_id, pair_sire_id)

            all_shearings = list_fiber_shearings(uid)
            genetics_report = compute_genetics_scorecard(
                all_user_animals, herds, all_schedules, all_shearings
            )
            herd_bloodlines = [
                r for r in genetics_report["bloodlines"]
                if r.get("herd_id") is not None and int(r["herd_id"]) == sh_id
            ]
            herd_pairings = [
                p for p in genetics_report["pairings"]
                if sh_id in p["herd_ids"]
            ]

    return _render(
        request,
        "herds.html",
        user,
        "herds",
        herds=herds,
        selected_herd=selected_herd,
        is_fiber_herd=is_fiber_herd,
        is_alpaca_herd=is_alpaca_herd,
        active_tab=clean_tab,
        animals=animals,
        other_herd_animals=other_herd_animals,
        dam_options=dam_options,
        sire_options=sire_options,
        all_dam_options=all_dam_options,
        all_sire_options=all_sire_options,
        linked_batches=linked_batches,
        linkable_batches=linkable_batches,
        animal_litters=animal_litters,
        feed_logs=feed_logs,
        fiber_dash=fiber_dash,
        health_events=health_events,
        herd_withdrawal=herd_withdrawal,
        health_event_types=HEALTH_EVENT_TYPES,
        default_gestation_days=DEFAULT_GESTATION_DAYS,
        default_herd_gestation=default_herd_gestation,
        focused_animal=focused_animal,
        pedigree_tree=pedigree_tree,
        focused_offspring=focused_offspring,
        pair_dam_id=pair_dam_id,
        pair_sire_id=pair_sire_id,
        pairing_check=pairing_check,
        genetics_report=genetics_report,
        herd_bloodlines=herd_bloodlines,
        herd_pairings=herd_pairings,
        animal_purposes=ANIMAL_PURPOSES,
        animal_purpose_labels=ANIMAL_PURPOSE_LABELS,
        bag_weight=get_bag_weight(user_id=uid),
        herd_species_options=HERD_SPECIES,
        herd_type_options=HERD_TYPES,
        feed_category_options=HERD_FEED_CATEGORIES,
        feed_unit_options=HERD_FEED_UNITS,
        product_types=FIBER_PRODUCT_TYPES,
        output_units=FIBER_OUTPUT_UNITS,
        mill_statuses=MILL_LOT_STATUSES,
        alpaca_colors=ALPACA_FLEECE_COLORS,
        alpaca_fiber_grades=ALPACA_FIBER_GRADES,
        alpaca_animal_factors=ALPACA_ANIMAL_FACTORS,
        alpaca_shearing_factors=ALPACA_SHEARING_FACTORS,
        alpaca_factor_hints=ALPACA_FACTOR_HINTS,
        gdrive_connected=bool(get_google_drive_connection(uid)),
        can_manage=can_manage,
        msg=msg,
    )


@router.post("/herds/save")
def herd_save_submit(
    herd_id: str = Form(""),
    name: str = Form(...),
    species: str = Form("pig"),
    herd_type: str = Form("breeding"),
    head_count: int = Form(0),
    notes: str = Form(""),
    active: str = Form("1"),
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    hid = int(herd_id) if herd_id.strip().isdigit() else None
    if hid is not None and not get_herd(user["id"], hid):
        raise HTTPException(status_code=404, detail="Herd not found.")
    try:
        saved_id = save_herd(
            user["id"],
            name=name,
            species=species,
            herd_type=herd_type,
            head_count=head_count,
            notes=notes,
            herd_id=hid,
            active=active != "0",
        )
    except ValueError as exc:
        return _herd_redirect(hid, f"Error: {exc}")
    verb = "Updated" if hid else "Added"
    return _herd_redirect(saved_id, f"{verb} herd '{name.strip()}'.")


@router.post("/herds/{herd_id}/delete")
def herd_delete_submit(herd_id: int, user: dict = Depends(current_user)):
    _require_herd_manage(user)
    if not delete_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    return _herd_redirect("", "Removed herd.")


@router.post("/herds/{herd_id}/animals/save")
def herd_animal_save_submit(
    herd_id: int,
    animal_id: str = Form(""),
    name: str = Form(...),
    sex_role: str = Form(""),
    animal_purpose: str = Form(""),
    color: str = Form(""),
    fiber_grade: str = Form(""),
    fleece_factors: list[str] = Form([]),
    birth_year: str = Form(""),
    notes: str = Form(""),
    dam_animal_id: str = Form(""),
    sire_animal_id: str = Form(""),
    dam_external_name: str = Form(""),
    sire_external_name: str = Form(""),
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    aid = int(animal_id) if animal_id.strip().isdigit() else None
    byr = int(birth_year.strip()) if birth_year.strip().isdigit() else None
    dam_id = int(dam_animal_id.strip()) if dam_animal_id.strip().isdigit() else None
    sire_id = int(sire_animal_id.strip()) if sire_animal_id.strip().isdigit() else None
    try:
        save_herd_animal(
            user["id"],
            herd_id=herd_id,
            name=name,
            sex_role=sex_role,
            color=color,
            fiber_grade=fiber_grade,
            fleece_factors=fleece_factors,
            birth_year=byr,
            notes=notes,
            animal_id=aid,
            animal_purpose=animal_purpose,
            dam_animal_id=dam_id,
            sire_animal_id=sire_id,
            dam_external_name=dam_external_name,
            sire_external_name=sire_external_name,
        )
    except ValueError as exc:
        return _herd_redirect(herd_id, f"Error: {exc}")
    verb = "Updated" if aid else "Added"
    return _herd_redirect(herd_id, f"{verb} {name.strip()}.")


@router.post("/herds/{herd_id}/animals/{animal_id}/toggle")
def herd_animal_toggle_submit(
    herd_id: int,
    animal_id: int,
    active: int = Form(...),
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    toggle_herd_animal_active(user["id"], animal_id, bool(active))
    return _herd_redirect(
        herd_id, "Marked animal active." if active else "Retired animal from active count."
    )


@router.post("/herds/{herd_id}/animals/{animal_id}/delete")
def herd_animal_delete_submit(
    herd_id: int, animal_id: int, user: dict = Depends(current_user)
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    delete_herd_animal(user["id"], animal_id)
    return _herd_redirect(herd_id, "Removed animal from roster.")


@router.post("/herds/{herd_id}/feed/{log_id}/delete")
def herd_feed_delete_submit(
    herd_id: int, log_id: int, user: dict = Depends(current_user)
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    delete_herd_feed_log(user["id"], log_id)
    return _herd_redirect(herd_id, "Removed herd feed entry.")


@router.post("/herds/{herd_id}/shearings/add")
def herd_shearing_add_submit(
    herd_id: int,
    animal_id: str = Form(""),
    shear_date: str = Form(""),
    fleece_color: str = Form(""),
    fiber_grade: str = Form(""),
    fleece_factors: list[str] = Form([]),
    fleece_factors_submitted: str = Form(""),
    prime_lbs: str = Form("0"),
    seconds_lbs: str = Form("0"),
    total_lbs: str = Form("0"),
    shearing_fee: str = Form("0"),
    notes: str = Form(""),
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    aid = int(animal_id) if animal_id.strip().isdigit() else None
    try:
        add_fiber_shearing(
            user["id"],
            herd_id,
            animal_id=aid,
            shear_date=shear_date or local_today_iso(),
            fleece_color=fleece_color,
            fiber_grade=fiber_grade,
            fleece_factors=(
                fleece_factors if fleece_factors_submitted else (fleece_factors or None)
            ),
            prime_lbs=_parse_float(prime_lbs),
            seconds_lbs=_parse_float(seconds_lbs),
            total_lbs=_parse_float(total_lbs),
            shearing_fee=_parse_float(shearing_fee),
            notes=notes,
        )
        msg = "Logged shearing harvest."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _herd_redirect(herd_id, msg, tab="shearing")


@router.post("/herds/{herd_id}/shearings/{shearing_id}/delete")
def herd_shearing_delete_submit(
    herd_id: int, shearing_id: int, user: dict = Depends(current_user)
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    delete_fiber_shearing(user["id"], shearing_id)
    return _herd_redirect(herd_id, "Removed shearing record.", tab="shearing")


@router.post("/herds/{herd_id}/mill-lots/save")
async def herd_mill_lot_save_submit(
    herd_id: int, request: Request, user: dict = Depends(current_user)
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    form = await request.form()
    raw_lid = str(form.get("lot_id") or "").strip()
    lid = int(raw_lid) if raw_lid.isdigit() else None
    lot_name = str(form.get("lot_name") or "").strip()
    mill_name = str(form.get("mill_name") or "").strip()
    color_group = str(form.get("color_group") or "").strip()
    status = str(form.get("status") or "sent_to_mill").strip()
    sent_date = str(form.get("sent_date") or "").strip()
    received_date = str(form.get("received_date") or "").strip()
    ship_out = _parse_float(form.get("shipping_out_cost"))
    mill_fee = _parse_float(form.get("milling_fee"))
    ship_back = _parse_float(form.get("shipping_back_cost"))
    other_fee = _parse_float(form.get("other_handling_fee"))
    include_tax = str(form.get("include_in_tax_books") or "") == "1"
    notes = str(form.get("notes") or "").strip()
    manual_url = str(form.get("receipt_url") or "").strip()
    receipt_file = form.get("receipt_file")
    upload = receipt_file if (receipt_file is not None and getattr(receipt_file, "filename", "")) else None
    r_url, drive_id, warn = await _resolve_receipt_attachment(
        user["id"],
        upload,
        manual_url,
        received_date or sent_date or local_today_iso(),
        f"Fiber Mill ({lot_name or 'Lot'})",
    )

    inputs_payload: list[dict] | None = None
    raw_inputs_json = str(form.get("inputs_json") or "").strip()
    if raw_inputs_json:
        try:
            parsed_in = json.loads(raw_inputs_json)
            if isinstance(parsed_in, list):
                inputs_payload = parsed_in
        except json.JSONDecodeError:
            return _herd_redirect(herd_id, "Error: Invalid raw fleece allocation list.", tab="mill")
    elif form.get("inputs_submitted") or form.getlist("shearing_ids"):
        inputs_payload = []
        for sid_str in form.getlist("shearing_ids"):
            if str(sid_str).strip().isdigit():
                wt = _parse_float(form.get(f"raw_lbs_{sid_str}"))
                inputs_payload.append(
                    {"shearing_id": int(sid_str), "raw_lbs_used": wt}
                )

    try:
        save_fiber_mill_lot(
            user["id"],
            herd_id,
            lot_name=lot_name,
            mill_name=mill_name,
            color_group=color_group,
            status=status,
            sent_date=sent_date,
            received_date=received_date,
            shipping_out_cost=ship_out,
            milling_fee=mill_fee,
            shipping_back_cost=ship_back,
            other_handling_fee=other_fee,
            include_in_tax_books=include_tax,
            receipt_url=r_url,
            drive_file_id=drive_id,
            notes=notes,
            lot_id=lid,
            inputs=inputs_payload,
        )
        msg = ("Updated mill lot." if lid else f"Created mill lot '{lot_name}'.")
        if warn:
            msg += f" (Receipt upload note: {warn})"
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _herd_redirect(herd_id, msg, tab="mill")


@router.post("/herds/{herd_id}/mill-lots/{lot_id}/delete")
def herd_mill_lot_delete_submit(
    herd_id: int, lot_id: int, user: dict = Depends(current_user)
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    delete_fiber_mill_lot(user["id"], lot_id)
    return _herd_redirect(herd_id, "Removed mill lot (and reversed linked Iron Ledger restocks).", tab="mill")


@router.post("/herds/{herd_id}/mill-lots/{lot_id}/outputs/add")
def herd_mill_output_add_submit(
    herd_id: int,
    lot_id: int,
    product_type: str = Form("yarn_skein"),
    product_name: str = Form(...),
    unit: str = Form("skeins"),
    quantity: str = Form("1"),
    finished_weight_oz: str = Form("0"),
    ledger_sku_id: str = Form(""),
    sync_to_ledger: str = Form(""),
    notes: str = Form(""),
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    sku_val = int(ledger_sku_id) if ledger_sku_id.strip().isdigit() else None
    try:
        res = add_fiber_lot_output(
            user["id"],
            lot_id,
            product_type=product_type,
            product_name=product_name,
            unit=unit,
            quantity=_parse_float(quantity, 0.0),
            finished_weight_oz=_parse_float(finished_weight_oz, 0.0),
            ledger_sku_id=sku_val,
            sync_to_ledger=bool(sync_to_ledger) and bool(sku_val),
            notes=notes,
            created_by=user.get("actor_id", user["id"]),
        )
        sync_note = " & restocked Iron Ledger!" if res["synced_to_ledger"] else "."
        msg = f"Logged {res['quantity']:g} {unit} {product_name.strip()}{sync_note}"
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _herd_redirect(herd_id, msg, tab="mill")


@router.post("/herds/{herd_id}/mill-lots/{lot_id}/outputs/{output_id}/sync-ledger")
def herd_mill_output_sync_submit(
    herd_id: int,
    lot_id: int,
    output_id: int,
    ledger_sku_id: str = Form(""),
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    if not ledger_sku_id.strip().isdigit():
        return _herd_redirect(herd_id, "Error: Select an Iron Ledger product first.", tab="mill")
    try:
        res = sync_fiber_output_to_ledger(
            user["id"],
            output_id,
            int(ledger_sku_id),
            created_by=user.get("actor_id", user["id"]),
        )
        msg = f"Restocked +{res['quantity']:g} units into Iron Ledger!"
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _herd_redirect(herd_id, msg, tab="mill")


@router.post("/herds/{herd_id}/mill-lots/{lot_id}/outputs/{output_id}/delete")
def herd_mill_output_delete_submit(
    herd_id: int,
    lot_id: int,
    output_id: int,
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    if not get_herd(user["id"], herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    delete_fiber_lot_output(user["id"], output_id)
    return _herd_redirect(herd_id, "Removed finished output (and reversed Iron Ledger restock).", tab="mill")


@router.post("/herds/{herd_id}/link-batch")
def herd_link_batch_submit(
    herd_id: int,
    batch_id: int = Form(...),
    dam_animal_id: str = Form(""),
    sire_animal_id: str = Form(""),
    action: str = Form("link"),
    user: dict = Depends(current_user),
):
    _require_herd_manage(user)
    uid = user["id"]
    if not get_herd(uid, herd_id):
        raise HTTPException(status_code=404, detail="Herd not found.")
    act = str(action or "link").strip().lower()
    if act == "unlink":
        ok = update_batch_lineage(uid, batch_id, None, None, None)
        if not ok:
            raise HTTPException(status_code=404, detail="Batch not found.")
        return _herd_redirect(herd_id, "Unlinked batch from herd.")

    dam_id = int(dam_animal_id.strip()) if dam_animal_id.strip().isdigit() else None
    sire_id = int(sire_animal_id.strip()) if sire_animal_id.strip().isdigit() else None
    try:
        ok = update_batch_lineage(uid, batch_id, herd_id, dam_id, sire_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Batch not found.")
        msg = "Linked batch & saved breeding parents."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _herd_redirect(herd_id, msg)
