"""Merchant farm website admin (/website) and public (/f/{slug}) routes."""

from __future__ import annotations

import csv
import html
import io
import json
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response

from inventory.sites import (
    InquiryRateLimitError,
    SECTION_META,
    SITE_HERO_STYLES,
    SITE_THEMES,
    SubscriberRateLimitError,
    count_listed_skus,
    count_new_site_inquiries,
    delete_site_inquiry,
    delete_site_media,
    get_public_site_by_slug,
    get_site_daily_stats_summary,
    get_site_media_blob,
    get_site_media_usage,
    get_site_settings,
    is_bot_user_agent,
    list_shop_products_for_website_admin,
    list_site_inquiries,
    list_site_marketplaces,
    list_site_media,
    list_site_subscribers,
    record_site_stat,
    reorder_site_gallery_media,
    reorder_site_products,
    reorder_site_sections,
    save_site_marketplaces,
    save_site_media,
    save_site_settings,
    submit_site_inquiry,
    subscribe_site_drop_alerts,
    unsubscribe_site_drop_alerts,
    update_site_inquiry_status,
    update_site_media,
    update_sku_site_promo,
)
from inventory.web import (
    Ctx,
    NeedsLogin,
    _csv_safe,
    _resolve_ctx,
    render,
    require,
    templates,
)
from shared.media import (
    RAW_MAX_IMAGE_BYTES,
    build_media_response_headers,
    etag_matches,
)
from shared.runtime_mode import get_runtime_mode
from shared.web import safe_redirect

router = APIRouter()


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip()[:64]
    if request.client and request.client.host:
        return str(request.client.host).strip()[:64]
    return ""


def _form_checked(value: object) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _wants_json(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    xrw = (request.headers.get("x-requested-with") or "").strip().lower()
    return "application/json" in accept or xrw == "fetch"


def _redirect_website(msg: str):
    return safe_redirect("/website", fallback="/website", msg=msg)


def _is_member_of_merchant(request: Request, merchant_id: int) -> bool:
    """Return True if the request has a valid session belonging to merchant_id (or super admin)."""
    try:
        ctx = _resolve_ctx(request)
    except NeedsLogin:
        return False
    target_mid = int(merchant_id)
    if ctx.is_admin or int(ctx.merchant_id) == target_mid:
        return True
    return any(int(ws.get("merchant_id") or 0) == target_mid for ws in (ctx.workspaces or []))


def _build_site_json_ld(
    site: dict,
    *,
    canonical_url: str,
    shop_url: str,
    og_image_url: str,
    shop_products: list[dict],
) -> str:
    """Build Schema.org LocalBusiness JSON-LD safely escaped for inline <script>."""
    farm_name = str(site.get("display_name") or site.get("merchant_name") or "").strip()
    description = str(
        site.get("tagline") or site.get("about_title") or farm_name
    ).strip()
    ld: dict[str, object] = {
        "@context": "https://schema.org",
        "@type": "LocalBusiness",
        "name": farm_name,
        "description": description,
        "url": canonical_url,
    }
    if og_image_url:
        ld["image"] = og_image_url
    if site.get("contact_phone"):
        ld["telephone"] = str(site["contact_phone"]).strip()
    if site.get("contact_email"):
        ld["email"] = str(site["contact_email"]).strip()
    if site.get("farm_address"):
        ld["address"] = str(site["farm_address"]).strip()
    if site.get("farm_hours"):
        ld["openingHours"] = str(site["farm_hours"]).strip()

    offers: list[dict[str, object]] = []
    for prod in shop_products:
        prod_name = str(prod.get("name") or "").strip()
        variant = str(prod.get("variant_name") or "").strip()
        full_name = f"{prod_name} - {variant}" if variant else prod_name
        eff_dollars = prod.get("effective_price_dollars")
        if eff_dollars is not None:
            price_str = f"{float(eff_dollars):.2f}"
        else:
            eff_cents = prod.get("effective_price_cents")
            if eff_cents is None:
                eff_cents = prod.get("price_cents") or 0
            price_str = f"{int(eff_cents) / 100:.2f}"
        offers.append(
            {
                "@type": "Offer",
                "itemOffered": {
                    "@type": "Product",
                    "name": full_name,
                },
                "price": price_str,
                "priceCurrency": "USD",
                "availability": "https://schema.org/InStock",
                "url": shop_url,
            }
        )
    if offers:
        ld["makesOffer"] = offers

    return json.dumps(ld, ensure_ascii=False).replace("</", "<\\/")


@router.get("/website")
def website_admin_page(
    request: Request,
    msg: str = "",
    ctx: Ctx = Depends(require("website")),
):
    site = get_site_settings(ctx.merchant_id)
    slug = (site.get("shop_slug") or "").strip()
    base = _base_url(request)
    media = list_site_media(ctx.merchant_id)
    usage = get_site_media_usage(ctx.merchant_id)
    return render(
        request,
        "website_admin.html",
        ctx,
        "website",
        site=site,
        themes=SITE_THEMES,
        hero_styles=SITE_HERO_STYLES,
        section_order=site["section_order"],
        section_meta=SECTION_META,
        shop_admin_products=list_shop_products_for_website_admin(ctx.merchant_id),
        site_url=f"{base}/f/{slug}" if slug else "",
        shop_url=f"{base}/shop/{slug}" if slug else "",
        logo_media=media["logo"],
        hero_media=media["hero"],
        gallery_media=media["gallery"],
        media_usage_bytes=usage["media_usage_bytes"],
        media_quota_bytes=usage["media_quota_bytes"],
        marketplaces=list_site_marketplaces(ctx.merchant_id),
        inquiries=list_site_inquiries(ctx.merchant_id),
        new_inquiry_count=count_new_site_inquiries(ctx.merchant_id),
        listed_sku_count=count_listed_skus(ctx.merchant_id),
        subscribers=list_site_subscribers(ctx.merchant_id, active_only=True),
        site_stats=get_site_daily_stats_summary(ctx.merchant_id, days=30),
        msg=msg,
    )


@router.get("/website/subscribers.csv")
def website_subscribers_csv(ctx: Ctx = Depends(require("website"))):
    rows = list_site_subscribers(ctx.merchant_id, active_only=True)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(["email", "name", "subscribed_at"])
    for row in rows:
        writer.writerow(
            [
                _csv_safe(row["email"]),
                _csv_safe(row["name"]),
                _csv_safe(row["created_at"]),
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="drop-alert-subscribers.csv"'
        },
    )


@router.post("/website/settings")
async def website_save_settings(
    request: Request,
    ctx: Ctx = Depends(require("website")),
):
    form = await request.form()
    try:
        saved = save_site_settings(
            ctx.merchant_id,
            site_enabled=_form_checked(form.get("site_enabled")),
            shop_slug=str(form.get("shop_slug") or ""),
            theme_key=str(form.get("theme_key") or "meadow"),
            hero_style=str(form.get("hero_style") or "banner"),
            display_name=str(form.get("display_name") or ""),
            tagline=str(form.get("tagline") or ""),
            about_title=str(form.get("about_title") or "About Our Farm"),
            about_body=str(form.get("about_body") or ""),
            highlights_text=str(form.get("highlights_text") or ""),
            announcement_text=str(form.get("announcement_text") or ""),
            announcement_url=str(form.get("announcement_url") or ""),
            show_shop_preview=_form_checked(form.get("show_shop_preview")),
            show_markets=_form_checked(form.get("show_markets")),
            show_homestead_drops=_form_checked(form.get("show_homestead_drops")),
            farm_address=str(form.get("farm_address") or ""),
            farm_hours=str(form.get("farm_hours") or ""),
            maps_url=str(form.get("maps_url") or ""),
            contact_email=str(form.get("contact_email") or ""),
            contact_phone=str(form.get("contact_phone") or ""),
            contact_form_enabled=_form_checked(form.get("contact_form_enabled")),
            social_instagram=str(form.get("social_instagram") or ""),
            social_facebook=str(form.get("social_facebook") or ""),
            faq_questions=[str(v) for v in form.getlist("faq_q")],
            faq_answers=[str(v) for v in form.getlist("faq_a")],
            preview_limit=form.get("preview_limit"),
        )
        if saved.get("site_enabled") and saved.get("shop_slug"):
            msg = f"Website settings saved. Live at /f/{saved['shop_slug']}."
        else:
            msg = "Website settings saved (site unpublished)."
    except ValueError as exc:
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/sections/reorder")
async def website_reorder_sections(
    request: Request,
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    content_type = (request.headers.get("content-type") or "").lower()
    raw_sections: list[str] | None = None
    reset = False
    try:
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(payload, dict):
                raise ValueError("Invalid section order payload.")
            reset = bool(payload.get("reset"))
            if not reset:
                sections_val = payload.get("sections")
                if sections_val is not None and not isinstance(sections_val, list):
                    raise ValueError("sections must be a list of section keys.")
                raw_sections = sections_val
        else:
            form = await request.form()
            reset = _form_checked(form.get("reset"))
            if not reset:
                collected: list[str] = []
                for val in form.getlist("sections"):
                    for part in str(val or "").split(","):
                        cleaned = part.strip()
                        if cleaned:
                            collected.append(cleaned)
                raw_sections = collected

        order = reorder_site_sections(ctx.merchant_id, None if reset else raw_sections)
        if wants_json:
            return JSONResponse({"ok": True, "section_order": order})
        msg = (
            "Homepage section order reset to default."
            if reset
            else "Homepage section order updated."
        )
    except ValueError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/products/reorder")
async def website_reorder_products(
    request: Request,
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    content_type = (request.headers.get("content-type") or "").lower()
    raw_ids: list = []
    try:
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("sku_ids"), list):
                raise ValueError("sku_ids must be a list of product IDs.")
            raw_ids = payload["sku_ids"]
        else:
            form = await request.form()
            for val in form.getlist("sku_ids"):
                for part in str(val or "").split(","):
                    cleaned = part.strip()
                    if cleaned:
                        raw_ids.append(cleaned)
        ordered_ids = reorder_site_products(ctx.merchant_id, raw_ids)
        if wants_json:
            return JSONResponse({"ok": True, "sku_ids": ordered_ids})
        msg = "Homepage product order updated."
    except ValueError as exc:
        if wants_json:
            status_code = 404 if "not found" in str(exc).lower() else 400
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=status_code)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/products/{sku_id}/promo")
async def website_update_product_promo(
    request: Request,
    sku_id: int,
    ctx: Ctx = Depends(require("website")),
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
                raise ValueError("Invalid promotion payload.")
            promo_kind = str(payload.get("promo_kind") or "")
            promo_badge = str(payload.get("promo_badge") or "")
            promo_price_dollars = payload.get("promo_price_dollars")
        else:
            form = await request.form()
            promo_kind = str(form.get("promo_kind") or "")
            promo_badge = str(form.get("promo_badge") or "")
            promo_price_dollars = form.get("promo_price_dollars")

        product = update_sku_site_promo(
            ctx.merchant_id,
            sku_id,
            promo_kind=promo_kind,
            promo_badge=promo_badge,
            promo_price_dollars=promo_price_dollars,
        )
        if wants_json:
            return JSONResponse({"ok": True, "product": product})
        msg = "Product promotion updated."
    except LookupError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=404)
        msg = f"Error: {exc}"
    except ValueError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/media")
async def website_upload_media(
    request: Request,
    slot: str = Form(""),
    caption: str = Form(""),
    alt_text: str = Form(""),
    focal_x: str = Form(""),
    focal_y: str = Form(""),
    fit_mode: str = Form(""),
    photo_file: UploadFile | None = File(None),
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    try:
        if photo_file is None or not photo_file.filename:
            raise ValueError("Please choose an image file to upload.")
        raw_bytes = await photo_file.read(RAW_MAX_IMAGE_BYTES + 1)
        saved = save_site_media(
            ctx.merchant_id,
            slot,
            raw_bytes,
            caption=caption,
            focal_x=focal_x if focal_x.strip() else 50.0,
            focal_y=focal_y if focal_y.strip() else 50.0,
            fit_mode=fit_mode if fit_mode.strip() else None,
            alt_text=alt_text,
        )
        if wants_json:
            usage = get_site_media_usage(ctx.merchant_id)
            return JSONResponse({"ok": True, "media": saved, **usage})
        msg = f"Uploaded {saved['slot']} image."
    except ValueError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/media/{media_id}/update")
async def website_update_media(
    request: Request,
    media_id: int,
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    content_type = (request.headers.get("content-type") or "").lower()
    focal_x = None
    focal_y = None
    fit_mode = None
    caption = None
    alt_text = None
    raw_photo: bytes | None = None
    try:
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(payload, dict):
                raise ValueError("Invalid update payload.")
            if "focal_x" in payload:
                focal_x = payload.get("focal_x")
            if "focal_y" in payload:
                focal_y = payload.get("focal_y")
            if "fit_mode" in payload:
                fit_mode = payload.get("fit_mode")
            if "caption" in payload:
                caption = str(payload.get("caption") or "")
            if "alt_text" in payload:
                alt_text = str(payload.get("alt_text") or "")
        else:
            form = await request.form()
            if "focal_x" in form:
                focal_x = form.get("focal_x")
            if "focal_y" in form:
                focal_y = form.get("focal_y")
            if "fit_mode" in form:
                fit_mode = str(form.get("fit_mode") or "")
            if "caption" in form:
                caption = str(form.get("caption") or "")
            if "alt_text" in form:
                alt_text = str(form.get("alt_text") or "")
            upload = form.get("photo_file")
            if upload is not None and hasattr(upload, "read"):
                filename = getattr(upload, "filename", "") or ""
                chunk = await upload.read(RAW_MAX_IMAGE_BYTES + 1)
                if chunk:
                    raw_photo = chunk
                elif filename:
                    raise ValueError("Uploaded image file is empty.")

        updated = update_site_media(
            ctx.merchant_id,
            media_id,
            focal_x=focal_x,
            focal_y=focal_y,
            fit_mode=fit_mode,
            caption=caption,
            alt_text=alt_text,
            data=raw_photo,
        )
        if wants_json:
            usage = get_site_media_usage(ctx.merchant_id)
            return JSONResponse({"ok": True, "media": updated, **usage})
        msg = f"Updated {updated['slot']} image."
    except ValueError as exc:
        if wants_json:
            status_code = 404 if "not found" in str(exc).lower() else 400
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=status_code)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/media/reorder")
async def website_reorder_media(
    request: Request,
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    content_type = (request.headers.get("content-type") or "").lower()
    raw_ids: list = []
    try:
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("media_ids"), list):
                raise ValueError("media_ids must be a list of gallery photo IDs.")
            raw_ids = payload["media_ids"]
        else:
            form = await request.form()
            for val in form.getlist("media_ids"):
                for part in str(val or "").split(","):
                    cleaned = part.strip()
                    if cleaned:
                        raw_ids.append(cleaned)
        gallery = reorder_site_gallery_media(ctx.merchant_id, raw_ids)
        if wants_json:
            return JSONResponse({"ok": True, "gallery": gallery})
        msg = "Gallery order updated."
    except ValueError as exc:
        if wants_json:
            status_code = 404 if "not found" in str(exc).lower() else 400
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=status_code)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/media/{media_id}/delete")
def website_delete_media(
    request: Request,
    media_id: int,
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    try:
        slot = delete_site_media(ctx.merchant_id, media_id)
        if wants_json:
            usage = get_site_media_usage(ctx.merchant_id)
            return JSONResponse(
                {"ok": True, "deleted_id": int(media_id), "slot": slot, **usage}
            )
        msg = "Deleted website image."
    except ValueError as exc:
        if wants_json:
            status_code = 404 if "not found" in str(exc).lower() else 400
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=status_code)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/markets")
async def website_save_markets(
    request: Request,
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    content_type = (request.headers.get("content-type") or "").lower()
    active_markets = list_site_marketplaces(ctx.merchant_id)
    updates: dict[int, tuple[bool, str]] = {}
    try:
        if "application/json" in content_type:
            try:
                payload = await request.json()
            except Exception as exc:
                raise ValueError("Invalid JSON request body.") from exc
            if not isinstance(payload, dict):
                raise ValueError("Invalid market schedule payload.")
            source = payload
        else:
            source = await request.form()

        for mp in active_markets:
            mp_id = mp["id"]
            show_on_site = _form_checked(source.get(f"show_on_site_{mp_id}"))
            schedule = str(source.get(f"schedule_{mp_id}") or "")
            updates[mp_id] = (show_on_site, schedule)

        count = save_site_marketplaces(ctx.merchant_id, updates)
        if wants_json:
            return JSONResponse({"ok": True, "message": "Market schedule visibility updated."})
        msg = f"Updated public market schedule ({count} venue{'s' if count != 1 else ''})."
    except ValueError as exc:
        if wants_json:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/inquiries/{inquiry_id}/status")
async def website_update_inquiry_status(
    request: Request,
    inquiry_id: int,
    ctx: Ctx = Depends(require("website")),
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
                raise ValueError("Invalid status payload.")
            status = str(payload.get("status") or "")
        else:
            form = await request.form()
            status = str(form.get("status") or "")
        updated = update_site_inquiry_status(ctx.merchant_id, inquiry_id, status)
        if wants_json:
            return JSONResponse(
                {"ok": True, "inquiry_id": int(updated["id"]), "status": updated["status"]}
            )
        msg = f"Inquiry marked {updated['status']}."
    except ValueError as exc:
        if wants_json:
            status_code = 404 if "not found" in str(exc).lower() else 400
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=status_code)
        msg = f"Error: {exc}"
    return _redirect_website(msg)


@router.post("/website/inquiries/{inquiry_id}/delete")
def website_delete_inquiry(
    request: Request,
    inquiry_id: int,
    ctx: Ctx = Depends(require("website")),
):
    wants_json = _wants_json(request)
    deleted = delete_site_inquiry(ctx.merchant_id, inquiry_id)
    if not deleted:
        if wants_json:
            return JSONResponse({"ok": False, "error": "Inquiry not found."}, status_code=404)
        return _redirect_website("Error: Inquiry not found.")
    if wants_json:
        return JSONResponse({"ok": True, "deleted_id": int(inquiry_id)})
    return _redirect_website("Inquiry deleted.")


@router.get("/f/{slug}")
def public_farm_site(request: Request, slug: str):
    preview_requested = request.query_params.get("preview") == "1"
    is_preview = False
    if preview_requested:
        data = get_public_site_by_slug(slug, allow_unpublished=True, allow_suspended=True)
        if data:
            site = data["site"]
            is_publicly_live = bool(site.get("site_enabled")) and not bool(site.get("suspended_at"))
            if not is_publicly_live:
                if _is_member_of_merchant(request, int(site["merchant_id"])):
                    is_preview = True
                else:
                    data = None
    else:
        data = get_public_site_by_slug(slug)

    if not data:
        raise HTTPException(status_code=404, detail="Farm website not found.")

    site = data["site"]
    is_readonly = get_runtime_mode() != "primary"
    if (
        not is_preview
        and not preview_requested
        and not is_readonly
        and not is_bot_user_agent(request.headers.get("user-agent"))
    ):
        record_site_stat(int(site["merchant_id"]), "site_views")

    raw_etag = data["etag"]
    etag = f'"{raw_etag.strip(chr(34))}-ro"' if is_readonly else raw_etag
    cache_ctrl = "public, max-age=60, stale-while-revalidate=300"
    if not is_preview and etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cache_ctrl})

    canonical_slug = site["shop_slug"]
    base = _base_url(request)
    canonical_url = f"{base}/f/{canonical_slug}"
    shop_url = f"{base}/shop/{canonical_slug}"
    og_media = data["hero_media"] or data["logo_media"]
    og_image_url = (
        f"{base}/site-media/{og_media['id']}?v={og_media['version']}"
        if og_media
        else ""
    )
    json_ld_json = _build_site_json_ld(
        site,
        canonical_url=canonical_url,
        shop_url=shop_url,
        og_image_url=og_image_url,
        shop_products=data["shop_products"],
    )
    resp = templates.TemplateResponse(
        request,
        "site_public.html",
        {
            "site": site,
            "logo_media": data["logo_media"],
            "hero_media": data["hero_media"],
            "gallery_media": data["gallery_media"],
            "shop_products": data["shop_products"],
            "preview_categories": data["preview_categories"],
            "has_hot_deals": data["has_hot_deals"],
            "has_featured": data["has_featured"],
            "total_listed_count": data["total_listed_count"],
            "public_markets": data["public_markets"],
            "homestead_drops": data["homestead_drops"],
            "site_url": canonical_url,
            "canonical_url": canonical_url,
            "shop_url": shop_url,
            "og_image_url": og_image_url,
            "json_ld_json": json_ld_json,
            "is_preview": is_preview,
            "is_readonly": is_readonly,
        },
    )
    if is_preview:
        resp.headers["Cache-Control"] = "private, no-store"
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    else:
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = cache_ctrl
    return resp


@router.get("/site-media/{media_id}")
def site_media_get(request: Request, media_id: int, v: str = ""):
    media = get_site_media_blob(media_id)
    if not media:
        raise HTTPException(status_code=404, detail="Media not found.")
    is_public = bool(media.get("is_public"))
    if not is_public:
        if not _is_member_of_merchant(request, int(media["merchant_id"])):
            raise HTTPException(status_code=404, detail="Media not found.")

    version = str(media.get("version") or "")
    if is_public:
        cache_ctrl = (
            "public, max-age=31536000, immutable"
            if v and version and v == version
            else "public, max-age=300"
        )
    else:
        cache_ctrl = "private, no-cache"
    headers = build_media_response_headers(version, cache_ctrl)
    if version and etag_matches(request.headers.get("if-none-match"), version):
        return Response(status_code=304, headers=headers)
    return Response(
        content=bytes(media["data"]),
        media_type=str(media["content_type"]),
        headers=headers,
    )


@router.post("/api/site/{slug}/contact")
async def public_site_contact(request: Request, slug: str):
    data = get_public_site_by_slug(slug)
    if not data:
        return JSONResponse({"error": "Farm website not found."}, status_code=404)
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": "Invalid JSON request body."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "Invalid contact payload."}, status_code=400)

    # Honeypot trap: pretend success without persisting or sending alerts.
    if str(payload.get("website") or "").strip():
        return JSONResponse({"ok": True}, status_code=200)

    try:
        result = submit_site_inquiry(
            slug,
            name=str(payload.get("name") or ""),
            email=str(payload.get("email") or ""),
            phone=str(payload.get("phone") or ""),
            message=str(payload.get("message") or ""),
            client_ip=_client_ip(request),
            manage_url=f"{_base_url(request)}/website",
        )
    except InquiryRateLimitError as exc:
        return JSONResponse({"error": str(exc)}, status_code=429)
    except LookupError:
        return JSONResponse({"error": "Farm website not found."}, status_code=404)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    return JSONResponse(result, status_code=200)


@router.post("/api/site/{slug}/subscribe")
async def public_site_subscribe(request: Request, slug: str):
    if get_runtime_mode() != "primary":
        return JSONResponse(
            {
                "ok": False,
                "error": "Signups are temporarily paused while the site is in read-only standby mode.",
            },
            status_code=503,
        )

    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON request body."},
                status_code=400,
            )
        if not isinstance(payload, dict):
            return JSONResponse(
                {"ok": False, "error": "Invalid signup payload."},
                status_code=400,
            )
        email = str(payload.get("email") or "")
        name = str(payload.get("name") or "")
        honeypot = str(payload.get("website") or "")
    else:
        form = await request.form()
        email = str(form.get("email") or "")
        name = str(form.get("name") or "")
        honeypot = str(form.get("website") or "")

    try:
        result = subscribe_site_drop_alerts(
            slug,
            email=email,
            name=name,
            client_ip=_client_ip(request),
            honeypot=honeypot,
        )
    except SubscriberRateLimitError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=429)
    except LookupError:
        return JSONResponse(
            {"ok": False, "error": "Farm website not found."},
            status_code=404,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    return JSONResponse(
        {
            "ok": True,
            "message": str(result.get("message") or "You're on the drop-alert list!"),
        },
        status_code=200,
    )


@router.get("/api/site/{slug}/unsubscribe")
def public_site_unsubscribe(request: Request, slug: str, token: str = ""):
    wants_json = _wants_json(request)
    if get_runtime_mode() != "primary":
        if wants_json:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Unsubscribe is temporarily paused while the site is in read-only standby mode.",
                },
                status_code=503,
            )
        return HTMLResponse(
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Temporarily Paused</title></head>"
            "<body style=\"font-family:system-ui,-apple-system,sans-serif;max-width:480px;margin:48px auto;padding:0 16px;line-height:1.5;\">"
            "<h1>Temporarily paused</h1>"
            "<p>This site is briefly in read-only maintenance mode. Please try your unsubscribe link again in a few minutes.</p>"
            "</body></html>",
            status_code=503,
        )

    result = unsubscribe_site_drop_alerts(slug, token)
    if not result:
        if wants_json:
            return JSONResponse(
                {"ok": False, "error": "Invalid or expired unsubscribe link."},
                status_code=404,
            )
        return HTMLResponse(
            "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>Invalid Unsubscribe Link</title></head>"
            "<body style=\"font-family:system-ui,-apple-system,sans-serif;max-width:480px;margin:48px auto;padding:0 16px;line-height:1.5;\">"
            "<h1>Link not found</h1>"
            "<p>This unsubscribe link is invalid or no longer active.</p>"
            "</body></html>",
            status_code=404,
        )

    if wants_json:
        return JSONResponse(result, status_code=200)

    escaped_farm = html.escape(result["farm_name"] or "this farm")
    escaped_email = html.escape(result["email"])
    safe_slug_url = html.escape(quote(str(slug or "").strip().lower(), safe="-_"))
    body = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>Unsubscribed · {escaped_farm}</title></head>"
        "<body style=\"font-family:system-ui,-apple-system,sans-serif;max-width:480px;margin:48px auto;padding:0 16px;color:#1c1917;line-height:1.5;\">"
        "<h1>You're unsubscribed</h1>"
        f"<p><strong>{escaped_email}</strong> has been removed from drop alerts for <strong>{escaped_farm}</strong>.</p>"
        f"<p><a href=\"/f/{safe_slug_url}\">Return to {escaped_farm}</a></p>"
        "</body></html>"
    )
    return HTMLResponse(body, status_code=200)


@router.get("/f/{slug}/robots.txt")
def public_site_robots(request: Request, slug: str):
    data = get_public_site_by_slug(slug)
    if not data:
        raise HTTPException(status_code=404, detail="Farm website not found.")
    canonical_slug = data["site"]["shop_slug"]
    base = _base_url(request)
    body = (
        "User-agent: *\n"
        f"Allow: /f/{canonical_slug}\n"
        f"Sitemap: {base}/f/{canonical_slug}/sitemap.xml\n"
    )
    return PlainTextResponse(body, headers={"Cache-Control": "public, max-age=300"})


@router.get("/f/{slug}/sitemap.xml")
def public_site_sitemap(request: Request, slug: str):
    data = get_public_site_by_slug(slug)
    if not data:
        raise HTTPException(status_code=404, detail="Farm website not found.")
    site = data["site"]
    canonical_slug = site["shop_slug"]
    base = _base_url(request)
    loc = xml_escape(f"{base}/f/{canonical_slug}")
    lastmod_raw = str(site.get("updated_at") or "").strip()[:10]
    lastmod_xml = f"<lastmod>{xml_escape(lastmod_raw)}</lastmod>" if len(lastmod_raw) == 10 else ""
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{loc}</loc>{lastmod_xml}</url>\n"
        "</urlset>\n"
    )
    return Response(
        content=body,
        media_type="application/xml",
        headers={"Cache-Control": "public, max-age=300"},
    )
