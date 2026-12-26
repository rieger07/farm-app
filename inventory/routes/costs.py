"""Product Costs & Supplies (COGS) routes: consumables catalog, purchases, and SKU recipe builds."""

from __future__ import annotations

import json
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from inventory.cogs import (
    UNIT_FAMILIES,
    UNIT_OPTIONS,
    adjust_consumable_stock,
    archive_consumable,
    copy_sku_recipe,
    create_consumable,
    delete_consumable,
    delete_consumable_ledger_entry,
    dollars_to_mills,
    format_mills,
    get_all_sku_costs_map,
    list_consumable_history,
    list_consumables,
    record_consumable_purchase,
    save_sku_recipe,
    update_consumable,
)
from inventory.stock import list_stock
from inventory.web import Ctx, _parse_dollars_to_cents, render, require, to_local

router = APIRouter()


def _parse_float(raw: object, default: float = 0.0, label: str = "Number") -> float:
    txt = str(raw or "").strip()
    if not txt:
        return default
    try:
        return float(txt)
    except ValueError as exc:
        raise ValueError(f"{label} must be a valid number.") from exc


@router.get("/costs")
def costs_page(
    request: Request,
    tab: str = "builds",
    show_archived: int = 0,
    msg: str = "",
    ctx: Ctx = Depends(require("costs")),
):
    active_tab = "supplies" if tab == "supplies" else "builds"
    skus = list_stock(ctx.merchant_id)
    sku_costs = get_all_sku_costs_map(ctx.merchant_id)
    all_consumables = list_consumables(ctx.merchant_id, include_archived=True)
    consumables = all_consumables if show_archived else [c for c in all_consumables if c["active"]]
    active_consumables = [c for c in all_consumables if c["active"]]

    product_rows = []
    for s in skus:
        cost = sku_costs.get(s["id"], {})
        product_rows.append({**s, "cost": cost})

    costed_count = sum(1 for r in product_rows if r["cost"].get("has_cost"))
    margins = [
        r["cost"]["margin_pct"]
        for r in product_rows
        if r["cost"].get("has_cost") and r["cost"].get("margin_pct") is not None
    ]
    avg_margin_pct = round(sum(margins) / len(margins), 1) if margins else None
    low_supplies = sum(
        1
        for c in active_consumables
        if c["status"] in ("low", "out_of_stock", "count_needed")
    )

    consumables_payload = [
        {
            "id": c["id"],
            "name": c["name"],
            "category": c["category"],
            "supplier": c["supplier"],
            "base_unit": c["base_unit"],
            "unit_label": c["unit_label"],
            "unit_family": c["unit_family"],
            "compatible_units": c["compatible_units"],
            "track_stock": c["track_stock"],
            "on_hand": c["on_hand"],
            "unit_cost_mills": c["unit_cost_mills"],
            "unit_cost_display": c["unit_cost_display"],
        }
        for c in active_consumables
    ]

    return render(
        request,
        "costs.html",
        ctx,
        "costs",
        active_tab=active_tab,
        show_archived=bool(show_archived),
        product_rows=product_rows,
        sku_costs=sku_costs,
        consumables=consumables,
        all_consumables=all_consumables,
        active_consumables=active_consumables,
        consumables_payload=consumables_payload,
        unit_options=UNIT_OPTIONS,
        unit_families=UNIT_FAMILIES,
        costed_count=costed_count,
        total_skus=len(product_rows),
        avg_margin_pct=avg_margin_pct,
        supplies_count=len(active_consumables),
        low_supplies=low_supplies,
        product_categories=sorted({s["category"] for s in skus if s["category"]}),
        supply_categories=sorted({c["category"] for c in consumables if c["category"]}),
        msg=msg,
    )


def _create_consumable_from_fields(merchant_id: int, user_id: int, data: dict) -> dict:
    entry_mode = str(data.get("entry_mode") or "direct").strip().lower()
    track_stock = str(data.get("track_stock") or "").strip().lower() in (
        "1",
        "true",
        "on",
        "yes",
    )
    thresh = _parse_float(data.get("low_stock_threshold"), 0.0, "Low-stock alert")
    if entry_mode == "pack":
        pack_qty = _parse_float(data.get("pack_qty"), 0.0, "Pack quantity")
        pack_unit = str(data.get("pack_unit") or data.get("base_unit") or "each")
        item_c = _parse_dollars_to_cents(str(data.get("pack_item_cost") or "0")) or 0
        ship_c = _parse_dollars_to_cents(str(data.get("pack_shipping") or "0")) or 0
        return create_consumable(
            merchant_id,
            str(data.get("name") or ""),
            category=str(data.get("category") or ""),
            supplier=str(data.get("supplier") or ""),
            base_unit=str(data.get("base_unit") or "each"),
            track_stock=track_stock,
            low_stock_threshold=thresh,
            pack_qty=pack_qty,
            pack_unit=pack_unit,
            pack_item_cost_cents=item_c,
            pack_shipping_cents=ship_c,
            notes=str(data.get("notes") or ""),
            created_by=user_id,
        )
    unit_mills = dollars_to_mills(data.get("unit_cost"))
    init_qty = _parse_float(data.get("initial_qty"), 0.0, "Starting stock")
    return create_consumable(
        merchant_id,
        str(data.get("name") or ""),
        category=str(data.get("category") or ""),
        supplier=str(data.get("supplier") or ""),
        base_unit=str(data.get("base_unit") or "each"),
        track_stock=track_stock,
        low_stock_threshold=thresh,
        unit_cost_mills=unit_mills,
        initial_qty=init_qty,
        notes=str(data.get("notes") or ""),
        created_by=user_id,
    )


@router.post("/costs/consumables/create")
async def costs_create_consumable(
    request: Request,
    ctx: Ctx = Depends(require("costs")),
):
    form = await request.form()
    try:
        created = _create_consumable_from_fields(
            ctx.merchant_id, ctx.user["id"], dict(form)
        )
        msg = f"Added supply {created['name']} ({created['unit_cost_display']}/{created['unit_label']})."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=supplies&msg={quote_plus(msg)}", status_code=303)


@router.post("/api/costs/consumables")
async def api_costs_create_consumable(
    request: Request,
    ctx: Ctx = Depends(require("costs")),
):
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("Invalid JSON payload.")
        created = _create_consumable_from_fields(ctx.merchant_id, ctx.user["id"], payload)
        return JSONResponse({"ok": True, "consumable": created})
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@router.post("/costs/consumables/{consumable_id}/edit")
def costs_edit_consumable(
    consumable_id: int,
    name: str = Form(...),
    category: str = Form(""),
    supplier: str = Form(""),
    base_unit: str = Form("each"),
    unit_cost: str = Form(""),
    track_stock: bool = Form(False),
    low_stock_threshold: str = Form("0"),
    notes: str = Form(""),
    ctx: Ctx = Depends(require("costs")),
):
    try:
        cost_mills = dollars_to_mills(unit_cost) if unit_cost.strip() != "" else None
        thresh = _parse_float(low_stock_threshold, 0.0, "Low-stock alert")
        upd = update_consumable(
            ctx.merchant_id,
            consumable_id,
            name=name,
            category=category,
            supplier=supplier,
            base_unit=base_unit,
            track_stock=track_stock,
            low_stock_threshold=thresh,
            unit_cost_mills=cost_mills,
            notes=notes,
            created_by=ctx.user["id"],
        )
        msg = f"Updated {upd['name']} ({upd['unit_cost_display']}/{upd['unit_label']})."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=supplies&msg={quote_plus(msg)}", status_code=303)


@router.post("/costs/consumables/{consumable_id}/purchase")
def costs_purchase_consumable(
    consumable_id: int,
    quantity: str = Form(...),
    unit: str = Form(""),
    item_cost: str = Form("0"),
    shipping: str = Form("0"),
    vendor: str = Form(""),
    note: str = Form(""),
    ctx: Ctx = Depends(require("costs")),
):
    try:
        qty_val = _parse_float(quantity, 0.0, "Purchase quantity")
        item_c = _parse_dollars_to_cents(item_cost) or 0
        ship_c = _parse_dollars_to_cents(shipping) or 0
        res = record_consumable_purchase(
            ctx.merchant_id,
            consumable_id,
            quantity=qty_val,
            unit=unit,
            item_cost_cents=item_c,
            shipping_cents=ship_c,
            vendor=vendor,
            note=note,
            created_by=ctx.user["id"],
        )
        msg = (
            f"Logged purchase (batch unit cost {format_mills(res['purchase_unit_cost_mills'])}; "
            f"active cost now {format_mills(res['unit_cost_mills'])})."
        )
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=supplies&msg={quote_plus(msg)}", status_code=303)


@router.post("/costs/consumables/{consumable_id}/stock")
def costs_adjust_consumable_stock(
    consumable_id: int,
    mode: str = Form("adjust"),
    quantity: str = Form(...),
    note: str = Form(""),
    ctx: Ctx = Depends(require("costs")),
):
    try:
        qty_val = _parse_float(quantity, 0.0, "Quantity")
        res = adjust_consumable_stock(
            ctx.merchant_id,
            consumable_id,
            mode=mode,
            quantity=qty_val,
            note=note,
            created_by=ctx.user["id"],
        )
        msg = f"Updated supply count ({res['delta']:+})."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=supplies&msg={quote_plus(msg)}", status_code=303)


@router.post("/costs/consumables/{consumable_id}/archive")
def costs_archive_consumable(
    consumable_id: int,
    restore: str = Form("0"),
    ctx: Ctx = Depends(require("costs")),
):
    is_restore = str(restore).strip() == "1"
    archive_consumable(ctx.merchant_id, consumable_id, active=is_restore)
    msg = "Restored supply." if is_restore else "Archived supply."
    return RedirectResponse(f"/costs?tab=supplies&msg={quote_plus(msg)}", status_code=303)


@router.post("/costs/consumables/{consumable_id}/delete")
def costs_delete_consumable(
    consumable_id: int,
    ctx: Ctx = Depends(require("costs")),
):
    try:
        delete_consumable(ctx.merchant_id, consumable_id)
        msg = "Deleted supply."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=supplies&msg={quote_plus(msg)}", status_code=303)


@router.post("/costs/consumables/ledger/{entry_id}/delete")
def costs_delete_consumable_ledger(
    entry_id: int,
    ctx: Ctx = Depends(require("costs")),
):
    try:
        res = delete_consumable_ledger_entry(ctx.merchant_id, entry_id)
        msg = (
            f"Removed supply entry #{res['entry_id']}. "
            f"Active cost is now {format_mills(res['unit_cost_mills'])}."
        )
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=supplies&msg={quote_plus(msg)}", status_code=303)


@router.get("/api/costs/consumables/{consumable_id}/history")
def api_consumable_history(
    consumable_id: int,
    ctx: Ctx = Depends(require("costs")),
):
    rows = list_consumable_history(ctx.merchant_id, consumable_id, limit=15)
    for r in rows:
        r["local_time"] = (
            to_local(r["created_at"])
            .strftime("%b %-d · %-I:%M %p")
            .replace("AM", "am")
            .replace("PM", "pm")
        )
    return {"entries": rows}


@router.post("/costs/recipes/{sku_id}")
async def costs_save_recipe(
    request: Request,
    sku_id: int,
    ctx: Ctx = Depends(require("costs")),
):
    ctype = (request.headers.get("content-type") or "").lower()
    is_json = "application/json" in ctype
    try:
        if is_json:
            payload = await request.json()
            if not isinstance(payload, dict):
                raise ValueError("Invalid JSON payload.")
            yield_qty = _parse_float(payload.get("yield_qty"), 1.0, "Batch yield")
            if payload.get("flat_cost_cents") is not None:
                flat_cents = max(0, int(payload.get("flat_cost_cents") or 0))
            else:
                flat_cents = _parse_dollars_to_cents(str(payload.get("flat_cost") or "0")) or 0
            notes = str(payload.get("notes") or "")
            items = list(payload.get("items") or [])
            components = list(payload.get("components") or [])
        else:
            form = await request.form()
            yield_qty = _parse_float(form.get("yield_qty"), 1.0, "Batch yield")
            flat_cents = _parse_dollars_to_cents(str(form.get("flat_cost") or "0")) or 0
            notes = str(form.get("notes") or "")
            items_raw = str(form.get("items_json") or "").strip()
            if items_raw:
                parsed = json.loads(items_raw)
                items = list(parsed) if isinstance(parsed, list) else []
            else:
                cids = form.getlist("consumable_id")
                qtys = form.getlist("quantity")
                units = form.getlist("unit")
                items = [
                    {
                        "consumable_id": cids[i],
                        "quantity": qtys[i] if i < len(qtys) else 0,
                        "unit": units[i] if i < len(units) else "",
                    }
                    for i in range(len(cids))
                ]
            comps_raw = str(form.get("components_json") or "").strip()
            if comps_raw:
                parsed_comps = json.loads(comps_raw)
                components = list(parsed_comps) if isinstance(parsed_comps, list) else []
            else:
                comp_ids = form.getlist("component_sku_id")
                comp_qtys = form.getlist("component_quantity")
                components = [
                    {
                        "component_sku_id": comp_ids[i],
                        "quantity": comp_qtys[i] if i < len(comp_qtys) else 0,
                    }
                    for i in range(len(comp_ids))
                ]

        res = save_sku_recipe(
            ctx.merchant_id,
            sku_id,
            yield_qty=yield_qty,
            flat_cost_cents=flat_cents,
            notes=notes,
            items=items,
            components=components,
        )
        if is_json:
            return JSONResponse({"ok": True, "cost": res})
        if res.get("has_cost"):
            msg = f"Saved product build (unit cost {res['unit_cost_display']})."
        elif res.get("has_build"):
            msg = "Saved product build (add costs to component products to calculate unit cost)."
        else:
            msg = "Cleared product build."
    except (ValueError, json.JSONDecodeError) as exc:
        if is_json:
            return JSONResponse({"error": str(exc)}, status_code=400)
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=builds&msg={quote_plus(msg)}", status_code=303)


@router.post("/costs/recipes/{sku_id}/copy")
def costs_copy_recipe(
    sku_id: int,
    source_sku_id: int = Form(...),
    ctx: Ctx = Depends(require("costs")),
):
    try:
        res = copy_sku_recipe(ctx.merchant_id, source_sku_id, sku_id)
        msg = f"Copied product build (unit cost {res['unit_cost_display']})."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/costs?tab=builds&msg={quote_plus(msg)}", status_code=303)
