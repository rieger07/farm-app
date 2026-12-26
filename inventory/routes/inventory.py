"""Stock counts, SKU ledger adjustments, and stock history routes."""

import math
from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response

from inventory import sync
from inventory.cogs import (
    deduct_recipe_components_for_restock,
    deduct_recipe_supplies_for_restock,
    get_all_sku_costs_map,
    list_consumables,
)
from inventory.db import get_connection
from inventory.merchants import get_cogs_enabled, get_default_stock_mode
from inventory.stock import (
    add_ledger_entry,
    delete_manual_stock_entry,
    delete_sku_photo,
    fmt_qty,
    get_sku_photo,
    list_sku_history,
    list_stock,
    set_cost_override,
    set_low_stock_threshold,
    set_quick_sale_visibility,
    set_sell_mode,
    set_shop_listing,
    set_sku_photo,
    set_stock_count,
    summarize_stock_valuation,
    update_sku_photo_framing,
)
from inventory.web import Ctx, NeedsLogin, _resolve_ctx, render, require, to_local
from shared.media import (
    RAW_MAX_IMAGE_BYTES,
    build_media_response_headers,
    etag_matches,
)

router = APIRouter()


_STOCK_PRIORITY = {
    "count_needed": 0,
    "out_of_stock": 1,
    "low": 2,
    "in_stock": 3,
}


def _wants_json(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    xrw = (request.headers.get("x-requested-with") or "").strip().lower()
    return "application/json" in accept or xrw == "fetch"


def _parse_optional_cost_cents(raw: str | None) -> int | None:
    text = (raw or "").strip().replace("$", "").replace(",", "")
    if not text:
        return None
    val = float(text)
    if not math.isfinite(val) or val < 0:
        raise ValueError("Unit cost must be $0.00 or more.")
    return round(val * 100)


@router.get("/inventory")
def inventory_page(
    request: Request, msg: str = "", ctx: Ctx = Depends(require("inventory"))
):
    rows = list_stock(ctx.merchant_id)
    rows.sort(key=lambda r: _STOCK_PRIORITY.get(r["status"], 9))
    cogs_on = get_cogs_enabled(ctx.merchant_id)
    sku_costs = get_all_sku_costs_map(ctx.merchant_id) if cogs_on else {}
    restock_deductions: dict[int, list[dict]] = {}
    recipe_cost_labels: dict[int, str] = {}
    if cogs_on and sku_costs:
        on_hand_map = {c["id"]: c["on_hand"] for c in list_consumables(ctx.merchant_id)}
        sku_on_hand_map = {r["id"]: r["on_hand"] for r in rows}
        for r in rows:
            sc = sku_costs.get(r["id"])
            if sc and sc.get("has_cost"):
                r["cost_cents"] = sc["unit_cost_cents"]
                r["cost_source"] = "recipe"
                r["unit_cost_display"] = sc["unit_cost_display"]
                r["recipe_margin_pct"] = sc["margin_pct"]
                recipe_cost_labels[r["id"]] = sc["unit_cost_display"]
                if r["is_valued"]:
                    qty_pos = max(float(r["on_hand"]), 0.0)
                    r["stock_cost_cents"] = round(qty_pos * int(r["cost_cents"]))
        for sid, sc in sku_costs.items():
            ded_list: list[dict] = []
            for cd in sc.get("component_deductions") or []:
                ded_list.append(
                    {
                        "kind": "product",
                        "component_sku_id": cd["component_sku_id"],
                        "name": cd["name"],
                        "base_unit_label": cd["stock_unit"],
                        "qty_per_unit": cd["qty_per_unit"],
                        "on_hand": sku_on_hand_map.get(cd["component_sku_id"], 0),
                    }
                )
            for td in sc.get("tracked_deductions") or []:
                ded_list.append(
                    {
                        "kind": "supply",
                        "consumable_id": td["consumable_id"],
                        "name": td["name"],
                        "base_unit_label": td["base_unit_label"],
                        "qty_per_unit": td["qty_per_unit"],
                        "on_hand": on_hand_map.get(td["consumable_id"], 0),
                    }
                )
            if ded_list:
                restock_deductions[sid] = ded_list
    return render(
        request, "inventory.html", ctx, "inventory",
        rows=rows,
        sku_costs=sku_costs,
        restock_deductions=restock_deductions,
        recipe_cost_labels=recipe_cost_labels,
        units=fmt_qty(sum(max(r["on_hand"], 0) for r in rows if r.get("sell_mode") != "lb_stock_lb")),
        lbs=fmt_qty(sum(max(r["on_hand"], 0) for r in rows if r.get("sell_mode") == "lb_stock_lb")),
        low=sum(1 for r in rows if r["status"] in ("low", "out_of_stock", "count_needed")),
        valuation=summarize_stock_valuation(rows),
        categories=sorted({r["category"] for r in rows if r["category"]}),
        default_stock_mode=get_default_stock_mode(ctx.merchant_id),
        msg=msg,
    )


@router.post("/inventory/stock")
async def inventory_update_stock(
    sku_id: int = Form(...),
    mode: str = Form("restock"),
    quantity: str = Form(""),
    low_stock_threshold: float = Form(10),
    sell_mode: str = Form(""),
    cost_present: str = Form(""),
    cost_dollars: str = Form(""),
    quick_sale_present: str = Form(""),
    show_in_quick_sale: bool = Form(False),
    shop_listing_present: str = Form(""),
    listed_on_shop: bool = Form(False),
    deduct_supplies: bool = Form(False),
    remove_photo: bool = Form(False),
    focal_x: str = Form(""),
    focal_y: str = Form(""),
    fit_mode: str = Form(""),
    photo_file: UploadFile | None = File(None),
    note: str = Form(""),
    ctx: Ctx = Depends(require("inventory")),
):
    try:
        qty_text = (quantity or "").strip()
        qty = None
        if qty_text:
            raw_qty = float(qty_text)
            if not math.isfinite(raw_qty):
                raise ValueError("Invalid stock quantity.")
            qty = fmt_qty(raw_qty)
        parsed_cost = (
            _parse_optional_cost_cents(cost_dollars) if cost_present else None
        )

        set_low_stock_threshold(ctx.merchant_id, sku_id, low_stock_threshold)
        if sell_mode:
            set_sell_mode(ctx.merchant_id, sku_id, sell_mode)
        if quick_sale_present:
            set_quick_sale_visibility(ctx.merchant_id, sku_id, show_in_quick_sale)
        if shop_listing_present:
            set_shop_listing(ctx.merchant_id, sku_id, bool(listed_on_shop))
        if cost_present:
            set_cost_override(ctx.merchant_id, sku_id, parsed_cost)
        if remove_photo:
            delete_sku_photo(ctx.merchant_id, sku_id)
        elif photo_file is not None and photo_file.filename:
            raw_photo = await photo_file.read(RAW_MAX_IMAGE_BYTES + 1)
            set_sku_photo(
                ctx.merchant_id,
                sku_id,
                raw_photo,
                focal_x=focal_x if focal_x.strip() else 50.0,
                focal_y=focal_y if focal_y.strip() else 50.0,
                fit_mode=fit_mode if fit_mode.strip() else "cover",
            )

        if qty is not None:
            unit_lbl = "lb" if sell_mode == "lb_stock_lb" else "units"
            if mode == "set":
                set_stock_count(
                    ctx.merchant_id, sku_id, qty, note=note, created_by=ctx.user["id"]
                )
                msg = f"Set stock count to {qty} {unit_lbl}."
            elif mode == "restock":
                deducted_note = ""
                if qty != 0:
                    ledger_id = add_ledger_entry(
                        ctx.merchant_id,
                        sku_id,
                        abs(qty),
                        "restock",
                        note=note or "Restock",
                        created_by=ctx.user["id"],
                    )
                    if deduct_supplies and get_cogs_enabled(ctx.merchant_id):
                        conn = get_connection()
                        try:
                            s_row = conn.execute(
                                "SELECT name, variant_name FROM skus WHERE id = ? AND merchant_id = ?",
                                (int(sku_id), int(ctx.merchant_id)),
                            ).fetchone()
                            s_lbl = (
                                s_row["name"] + (f" · {s_row['variant_name']}" if s_row["variant_name"] else "")
                                if s_row
                                else ""
                            )
                            deducted_sup = deduct_recipe_supplies_for_restock(
                                conn,
                                ctx.merchant_id,
                                sku_id,
                                abs(qty),
                                ledger_id,
                                sku_label=s_lbl,
                                created_by=ctx.user["id"],
                            )
                            deducted_comp = deduct_recipe_components_for_restock(
                                conn,
                                ctx.merchant_id,
                                sku_id,
                                abs(qty),
                                ledger_id,
                                sku_label=s_lbl,
                                created_by=ctx.user["id"],
                            )
                            conn.commit()
                        finally:
                            conn.close()
                        note_parts = []
                        if deducted_comp:
                            comp_parts = ", ".join(
                                f"{d['qty']} {d['unit_label']} {d['name']}" for d in deducted_comp
                            )
                            note_parts.append(f"products: {comp_parts}")
                        if deducted_sup:
                            sup_parts = ", ".join(
                                f"{d['qty']} {d['unit_label']} {d['name']}" for d in deducted_sup
                            )
                            note_parts.append(f"supplies: {sup_parts}")
                        if note_parts:
                            deducted_note = f" (deducted {'; '.join(note_parts)})"
                msg = f"Added {abs(qty)} {unit_lbl} to stock{deducted_note}."
            else:
                if qty != 0:
                    add_ledger_entry(
                        ctx.merchant_id,
                        sku_id,
                        qty,
                        "adjustment",
                        note=note or "Adjustment",
                        created_by=ctx.user["id"],
                    )
                msg = f"Adjusted stock by {qty:+} {unit_lbl}."
        else:
            msg = "Updated product settings."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/inventory?msg={quote_plus(msg)}", status_code=303)


@router.post("/inventory/sku/{sku_id}/photo-framing")
async def inventory_update_sku_photo_framing(
    request: Request,
    sku_id: int,
    ctx: Ctx = Depends(require("inventory")),
):
    wants_json = _wants_json(request)
    content_type = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(payload, dict):
                raise ValueError("Invalid framing payload.")
        else:
            form = await request.form()
            payload = dict(form)
        updated = update_sku_photo_framing(
            ctx.merchant_id,
            sku_id,
            focal_x=payload.get("focal_x"),
            focal_y=payload.get("focal_y"),
            fit_mode=payload.get("fit_mode"),
        )
        if wants_json:
            return JSONResponse({"ok": True, **updated})
        msg = "Updated product photo framing."
    except ValueError as exc:
        if wants_json:
            status_code = 404 if "not found" in str(exc).lower() else 400
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=status_code)
        msg = f"Error: {exc}"
    return RedirectResponse(f"/inventory?msg={quote_plus(msg)}", status_code=303)


@router.post("/inventory/sync-photos")
def inventory_sync_photos(
    request: Request,
    ctx: Ctx = Depends(require("inventory")),
):
    wants_json = _wants_json(request)
    try:
        result = sync.sync_missing_zettle_photos(ctx.merchant_id)
        imported = int(result.get("imported") or 0)
        skipped = int(result.get("skipped") or 0)
        failed = int(result.get("failed") or 0)
        remaining = int(result.get("remaining") or 0)
        if wants_json:
            return JSONResponse(
                {
                    "ok": True,
                    "imported": imported,
                    "skipped": skipped,
                    "failed": failed,
                    "remaining": remaining,
                }
            )
        parts = [f"Imported {imported} photo{'s' if imported != 1 else ''}"]
        if skipped:
            parts.append(f"{skipped} skipped")
        if failed:
            parts.append(f"{failed} failed")
        if remaining:
            parts.append(f"{remaining} remaining")
        msg = "Zettle photo sync: " + ", ".join(parts) + "."
    except Exception as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        msg = f"Error: {exc}"
    return RedirectResponse(f"/inventory?msg={quote_plus(msg)}", status_code=303)


@router.get("/sku-photo/{sku_id}")
def sku_photo_get(request: Request, sku_id: int, v: str = ""):
    photo = get_sku_photo(sku_id)
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found.")
    is_public = bool(
        int(photo.get("active") or 0)
        and int(photo.get("listed_on_shop") or 0)
        and (int(photo.get("shop_enabled") or 0) or int(photo.get("site_enabled") or 0))
    )
    if not is_public:
        try:
            ctx = _resolve_ctx(request)
        except NeedsLogin:
            raise HTTPException(status_code=404, detail="Photo not found.")
        if not ctx.is_admin and int(ctx.merchant_id) != int(photo["merchant_id"]):
            raise HTTPException(status_code=404, detail="Photo not found.")
    version = str(photo.get("photo_version") or "")
    cache_scope = "public" if is_public else "private"
    if v and version and v == version:
        cache_ctrl = f"{cache_scope}, max-age=31536000, immutable"
    elif is_public:
        cache_ctrl = "public, max-age=300"
    else:
        cache_ctrl = "private, no-cache"
    headers = build_media_response_headers(version, cache_ctrl)
    if version and etag_matches(request.headers.get("if-none-match"), version):
        return Response(status_code=304, headers=headers)
    return Response(
        content=bytes(photo["data"]),
        media_type=str(photo["content_type"]),
        headers=headers,
    )


@router.get("/api/stock/{sku_id}/history")
def api_stock_history(sku_id: int, ctx: Ctx = Depends(require("inventory"))):
    rows = list_sku_history(ctx.merchant_id, sku_id, limit=8)
    for r in rows:
        r["local_time"] = (
            to_local(r["created_at"])
            .strftime("%b %-d · %-I:%M %p")
            .replace("AM", "am")
            .replace("PM", "pm")
        )
    return {"entries": rows}


@router.post("/inventory/stock/ledger/{entry_id}/delete")
def inventory_delete_stock_entry(
    entry_id: int,
    ctx: Ctx = Depends(require("inventory")),
):
    try:
        res = delete_manual_stock_entry(ctx.merchant_id, entry_id)
        rev_comp = int(res.get("reversed_components") or 0)
        rev_sup = int(res.get("reversed_supplies") or 0)
        rev_parts = []
        if rev_comp:
            rev_parts.append(f"{rev_comp} component deduction{'s' if rev_comp != 1 else ''}")
        if rev_sup:
            rev_parts.append(f"{rev_sup} supply deduction{'s' if rev_sup != 1 else ''}")
        suffix = f" (reversed {', '.join(rev_parts)})" if rev_parts else ""
        msg = f"Removed stock ledger entry #{res['entry_id']}{suffix}."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return RedirectResponse(f"/inventory?msg={quote_plus(msg)}", status_code=303)
