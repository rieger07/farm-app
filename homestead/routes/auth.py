"""Public pages, authentication, session switching, and health check routes."""

from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from homestead.db.core import (
    authenticate_user,
    count_users,
    create_user,
    delete_user_session,
    get_user_by_session_token,
    is_public_registration_enabled,
)
from homestead.db.workspaces import ensure_user_merchant_workspace
from homestead.web import (
    COOKIE,
    MERCHANT_COOKIE,
    _cookie_secure,
    _set_session_cookie,
    current_user,
    templates,
)
from shared.db import is_demo_request
from shared.demo import (
    DEMO_SESSION_MAX_AGE,
    HOMESTEAD_DEMO_COOKIE,
    ensure_demo_db,
    is_demo_enabled,
)
from shared.runtime_mode import build_health_payload, build_ready_payload
from shared.web import safe_redirect

router = APIRouter()


@router.post("/switch-merchant")
def switch_merchant_submit(
    request: Request,
    merchant_id: int = Form(...),
    next_url: str = Form("/"),
    user: dict = Depends(current_user),
):
    allowed = {int(m["merchant_id"]) for m in user.get("merchants", [])}
    resp = safe_redirect(next_url, fallback="/")
    if int(merchant_id) in allowed:
        resp.set_cookie(
            MERCHANT_COOKIE,
            str(int(merchant_id)),
            httponly=True,
            samesite="lax",
            secure=_cookie_secure(request),
            max_age=30 * 86400,
        )
    return resp


@router.get("/healthz")
def healthz():
    payload, code = build_health_payload("homestead")
    return JSONResponse(payload, status_code=code)


@router.get("/readyz")
def readyz():
    payload, code = build_ready_payload("homestead")
    return JSONResponse(payload, status_code=code)


@router.get("/home")
def public_home_page(request: Request):
    return templates.TemplateResponse(request, "home.html", {"request": request})


@router.get("/privacy")
def privacy_page(request: Request):
    return templates.TemplateResponse(request, "privacy.html", {"request": request})


@router.get("/terms")
def terms_page(request: Request):
    return templates.TemplateResponse(request, "terms.html", {"request": request})


@router.get("/login")
def login_page(request: Request, msg: str = ""):
    tok = request.cookies.get(COOKIE)
    if tok and get_user_by_session_token(tok):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request, "login.html",
        {
            "request": request,
            "msg": msg,
            "first_setup": count_users() == 0,
            "reg_open": is_public_registration_enabled(),
        },
    )


@router.post("/login")
def login_submit(request: Request, username: str = Form(...), password: str = Form(...)):
    user = authenticate_user(username, password)
    if not user:
        return RedirectResponse("/login?msg=" + quote_plus("Invalid username or password."), status_code=303)
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(HOMESTEAD_DEMO_COOKIE)
    _set_session_cookie(resp, request, user["id"])
    return resp


@router.post("/register")
def register_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    display_name: str = Form(""),
    timezone: str = Form(""),
):
    if count_users() > 0 and not is_public_registration_enabled():
        return RedirectResponse("/login?msg=" + quote_plus("Registration is closed."), status_code=303)
    try:
        user = create_user(username, password, display_name=display_name)
    except ValueError as exc:
        return RedirectResponse("/login?msg=" + quote_plus(str(exc)), status_code=303)
    ensure_user_merchant_workspace(user, timezone=timezone or None)
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(HOMESTEAD_DEMO_COOKIE)
    _set_session_cookie(resp, request, user["id"])
    return resp


@router.post("/logout")
def logout_submit(request: Request):
    tok = request.cookies.get(COOKIE)
    if tok:
        delete_user_session(tok)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE)
    resp.delete_cookie(HOMESTEAD_DEMO_COOKIE)
    return resp


@router.get("/demo")
def demo_enter(request: Request, next: str = "/"):
    if not is_demo_enabled():
        return RedirectResponse("/login", status_code=303)
    ensure_demo_db(force=False)
    target = "/" if not next or next.startswith(("/demo", "/login", "/logout")) else next
    resp = safe_redirect(target, fallback="/")
    resp.set_cookie(
        HOMESTEAD_DEMO_COOKIE,
        "1",
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request),
        max_age=DEMO_SESSION_MAX_AGE,
    )
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.post("/demo/reset")
def demo_reset_submit(next_url: str = Form("/")):
    if not is_demo_request():
        return RedirectResponse("/demo", status_code=303)
    did_reset, status = ensure_demo_db(force=True)
    if did_reset:
        msg = "Demo environment restored to its clean Meadowbrook baseline."
    elif status.startswith("cooldown:"):
        secs = status.split(":", 1)[1]
        msg = f"Demo was just reset. Please wait {secs}s before resetting again."
    else:
        msg = "Demo environment is up to date."
    dest = "/" if not next_url or next_url.startswith(("/demo", "/login", "/logout")) else next_url
    return safe_redirect(dest, fallback="/", msg=msg, msg_param="demo_msg")


@router.get("/demo/exit")
@router.post("/demo/exit")
def demo_exit():
    resp = RedirectResponse("/", status_code=303)
    resp.delete_cookie(HOMESTEAD_DEMO_COOKIE)
    resp.headers["Cache-Control"] = "no-store"
    return resp
