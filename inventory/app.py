"""Iron Ledger — FastAPI web app entrypoint."""

import asyncio
from contextlib import asynccontextmanager
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from inventory import sync, zettle
from inventory.db import init_inventory_db
from inventory.routes import (
    admin,
    auth,
    billing,
    costs,
    inventory,
    market_day,
    quick_sale,
    sales,
    settings,
    shop,
    sites,
)
from inventory.web import (
    BASE,
    Forbidden,
    NeedsLogin,
    local_tz,
    templates,
)
from shared.demo import DemoModeMiddleware, INVENTORY_BLOCKED_RULES, INVENTORY_DEMO_COOKIE
from shared.runtime_mode import RuntimeModeMiddleware, is_fenced_by_peer, is_primary_mode
from shared.web import RevalidatingStatic, mount_shared_static

__all__ = ["app", "local_tz"]


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_inventory_db()
    task = None
    interval = int(os.environ.get("ZETTLE_POLL_SECONDS", "300"))
    if zettle.configured() and interval > 0:
        async def poll():
            await asyncio.sleep(5)
            while True:
                if is_primary_mode() and not is_fenced_by_peer():
                    await asyncio.to_thread(sync.sync_all)
                await asyncio.sleep(interval)

        task = asyncio.create_task(poll())
    yield
    if task:
        task.cancel()


app = FastAPI(title="iron ledger", lifespan=lifespan)
app.add_middleware(RuntimeModeMiddleware, redirect_fallback="/inventory")
app.add_middleware(
    DemoModeMiddleware,
    app_name="inventory",
    cookie_name=INVENTORY_DEMO_COOKIE,
    blocked_rules=INVENTORY_BLOCKED_RULES,
    redirect_fallback="/inventory",
)
app.mount("/static", RevalidatingStatic(directory=BASE / "static"), name="static")
mount_shared_static(app, templates)


@app.exception_handler(NeedsLogin)
async def _needs_login(request: Request, exc: NeedsLogin):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "login_required"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(Forbidden)
async def _forbidden(request: Request, exc: Forbidden):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return RedirectResponse(exc.redirect, status_code=303)


for _router in (
    auth.router,
    inventory.router,
    sales.router,
    costs.router,
    market_day.router,
    quick_sale.router,
    settings.router,
    shop.router,
    sites.router,
    admin.router,
    billing.router,
):
    app.include_router(_router)
