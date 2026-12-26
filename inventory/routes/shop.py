"""Farm Stand public storefront & order-hold management routes."""

from shared.runtime_mode import get_runtime_mode
from shared.web import safe_redirect

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from inventory.sites import is_bot_user_agent, record_site_stat

from inventory.shop import (
    SHOP_ACCESS_MODES,
    SHOP_ACCESS_MODE_LABELS,
    SHOP_PAYMENT_METHODS,
    STAFF_PAYMENT_METHODS,
    ShopAccessDeniedError,
    TooManyHoldsError,
    cancel_shop_order,
    complete_shop_order,
    count_open_shop_orders,
    create_public_shop_order_atomic,
    get_public_shop_by_slug,
    get_shop_settings,
    list_shop_orders,
    mark_shop_order_packed,
    save_shop_settings,
)
from inventory.stock import bulk_set_shop_listing, list_stock
from inventory.web import Ctx, Forbidden, render, require, templates

router = APIRouter()

_VALID_STATUS_FILTERS = ("open", "completed", "cancelled", "all")


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return str(request.client.host).strip()[:64]
    return ""


def _redirect_farm_stand(msg: str, status_filter: str = "open") -> RedirectResponse:
    base = "/farm-stand"
    if status_filter in _VALID_STATUS_FILTERS and status_filter != "open":
        base = f"/farm-stand?status={status_filter}"
    return safe_redirect(base, fallback="/farm-stand", msg=msg)


def _error_status_for_order(exc: ValueError) -> int:
    text = str(exc).lower()
    if "not found" in text or "no farm stand" in text:
        return 404
    if any(
        needle in text
        for needle in ("left in stock", "out of stock", "insufficient", "only ", "no longer available")
    ):
        return 409
    return 400


@router.get("/farm-stand")
def farm_stand_page(
    request: Request,
    status: str = "open",
    msg: str = "",
    ctx: Ctx = Depends(require("farm_stand")),
):
    status_filter = status if status in _VALID_STATUS_FILTERS else "open"
    shop_cfg = get_shop_settings(ctx.merchant_id)
    slug = (shop_cfg.get("shop_slug") or "").strip()
    shop_url = f"{_base_url(request)}/shop/{slug}" if slug else ""
    open_orders = list_shop_orders(ctx.merchant_id, status_filter="open")
    recent_orders = (
        open_orders
        if status_filter == "open"
        else list_shop_orders(ctx.merchant_id, status_filter=status_filter)
    )
    products = [
        p for p in list_stock(ctx.merchant_id) if (p.get("item_type") or "product") != "fee"
    ]
    categories = sorted({p["category"] for p in products if p.get("category")})
    has_uncategorized = any(not (p.get("category") or "").strip() for p in products)
    listed_count = sum(1 for p in products if p.get("listed_on_shop"))
    return render(
        request,
        "farm_stand.html",
        ctx,
        "farm_stand",
        shop_cfg=shop_cfg,
        shop_url=shop_url,
        open_orders=open_orders,
        open_count=count_open_shop_orders(ctx.merchant_id),
        recent_orders=recent_orders,
        products=products,
        categories=categories,
        has_uncategorized=has_uncategorized,
        listed_count=listed_count,
        status_filter=status_filter,
        can_manage=ctx.role in ("owner", "manager"),
        access_modes=SHOP_ACCESS_MODE_LABELS,
        payment_methods=STAFF_PAYMENT_METHODS,
        msg=msg,
    )


@router.post("/farm-stand/orders/{order_id}/pack")
def farm_stand_pack_order(
    order_id: int,
    packed: str = Form("1"),
    ctx: Ctx = Depends(require("farm_stand")),
):
    is_packed = str(packed).strip().lower() not in ("0", "false", "no", "off", "")
    try:
        order = mark_shop_order_packed(ctx.merchant_id, order_id, packed=is_packed)
        verb = "packed and ready" if is_packed else "moved back to held"
        msg = f"Order {order.get('order_code') or ('#' + str(order_id))} {verb}."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _redirect_farm_stand(msg)


@router.post("/farm-stand/orders/{order_id}/complete")
def farm_stand_complete_order(
    order_id: int,
    payment_method: str = Form(""),
    ctx: Ctx = Depends(require("farm_stand")),
):
    try:
        order = complete_shop_order(
            ctx.merchant_id,
            order_id,
            payment_method=payment_method.strip().lower(),
            actor_user_id=ctx.user["id"],
        )
        code = order.get("order_code") or f"#{order_id}"
        method = (order.get("payment_method") or payment_method or "cash").title()
        msg = f"Order {code} completed and marked paid ({method})."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _redirect_farm_stand(msg)


@router.post("/farm-stand/orders/{order_id}/cancel")
def farm_stand_cancel_order(
    order_id: int,
    ctx: Ctx = Depends(require("farm_stand")),
):
    try:
        order = cancel_shop_order(ctx.merchant_id, order_id)
        code = order.get("order_code") or f"#{order_id}"
        msg = f"Order {code} cancelled and reserved stock restored."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _redirect_farm_stand(msg)


@router.post("/farm-stand/settings")
def farm_stand_save_settings(
    shop_enabled: bool = Form(False),
    shop_slug: str = Form(""),
    shop_porch_enabled: bool = Form(False),
    shop_market_hold_enabled: bool = Form(False),
    shop_pickup_instructions: str = Form(""),
    shop_market_label: str = Form(""),
    shop_access_mode: str = Form("open"),
    shop_access_pin: str = Form(""),
    shop_max_open_holds: int = Form(3),
    shop_hold_expiry_hours: int = Form(24),
    ctx: Ctx = Depends(require("farm_stand")),
):
    if ctx.role not in ("owner", "manager"):
        raise Forbidden("/farm-stand")
    clean_pin = shop_access_pin.strip()
    try:
        cfg = save_shop_settings(
            ctx.merchant_id,
            shop_enabled=bool(shop_enabled),
            shop_slug=shop_slug,
            shop_porch_enabled=bool(shop_porch_enabled),
            shop_market_hold_enabled=bool(shop_market_hold_enabled),
            shop_pickup_instructions=shop_pickup_instructions,
            shop_market_label=shop_market_label,
            shop_access_mode=shop_access_mode,
            shop_access_pin=clean_pin if clean_pin else None,
            shop_max_open_holds=shop_max_open_holds,
            shop_hold_expiry_hours=shop_hold_expiry_hours,
        )
        if cfg.get("shop_enabled"):
            msg = f"Farm Stand settings saved. Live at /shop/{cfg['shop_slug']}."
        else:
            msg = "Farm Stand settings saved (storefront paused)."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _redirect_farm_stand(msg)


@router.post("/farm-stand/listings")
async def farm_stand_save_listings(
    request: Request,
    ctx: Ctx = Depends(require("farm_stand")),
):
    if ctx.role not in ("owner", "manager"):
        raise Forbidden("/farm-stand")
    form = await request.form()
    listed_sku_ids = [
        int(val) for val in form.getlist("listed_sku_ids") if str(val).strip().isdigit()
    ]
    try:
        bulk_set_shop_listing(ctx.merchant_id, listed_sku_ids)
        count = len(set(listed_sku_ids))
        msg = f"Updated Farm Stand listings ({count} product{'s' if count != 1 else ''} listed)."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _redirect_farm_stand(msg)


@router.get("/shop/{slug}")
def public_shop_page(request: Request, slug: str):
    shop = get_public_shop_by_slug(slug)
    if not shop:
        raise HTTPException(status_code=404, detail="Farm stand not found.")
    if (
        request.query_params.get("from") == "site"
        and get_runtime_mode() == "primary"
        and not is_bot_user_agent(request.headers.get("user-agent"))
    ):
        record_site_stat(int(shop["merchant_id"]), "shop_clicks")
    return templates.TemplateResponse(
        request,
        "shop_public.html",
        {
            "shop": shop,
            "payment_methods": SHOP_PAYMENT_METHODS,
            "shop_url": f"{_base_url(request)}/shop/{shop['shop_slug']}",
        },
    )


@router.post("/api/shop/{slug}/order")
async def public_shop_create_order(request: Request, slug: str):
    if not get_public_shop_by_slug(slug):
        return JSONResponse({"error": "Farm stand not found."}, status_code=404)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON request body."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "Invalid order payload."}, status_code=400)

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return JSONResponse({"error": "Please add at least one item to your order."}, status_code=400)

    try:
        result = create_public_shop_order_atomic(
            slug,
            customer_name=str(payload.get("customer_name") or ""),
            customer_phone=str(payload.get("customer_phone") or ""),
            customer_email=str(payload.get("customer_email") or ""),
            fulfillment_type=str(payload.get("fulfillment_type") or "porch"),
            pickup_note=str(payload.get("pickup_note") or ""),
            payment_method=str(payload.get("payment_method") or "venmo"),
            items=items,
            access_pin=str(payload.get("access_pin") or ""),
            client_ip=_client_ip(request),
            shop_manage_url=f"{_base_url(request)}/farm-stand",
        )
    except ShopAccessDeniedError:
        return JSONResponse(
            {"error": "Access denied. Check the Farm Stand PIN or use a phone/email on file with this farm."},
            status_code=403,
        )
    except TooManyHoldsError:
        return JSONResponse(
            {"error": "Open reservation limit reached. Pick up or cancel an existing hold before placing another."},
            status_code=429,
        )
    except LookupError:
        return JSONResponse(
            {"error": "This farm stand is not accepting online orders right now."},
            status_code=404,
        )
    except ValueError as exc:
        status = _error_status_for_order(exc)
        if status == 409:
            msg = "Requested quantity exceeds available stock. Refresh the page to see current availability."
        elif status == 404:
            msg = "This farm stand is not accepting online orders right now."
        else:
            msg = "Please check your contact info, pickup option, and item quantities."
        return JSONResponse({"error": msg}, status_code=status)

    return JSONResponse(result, status_code=200)
