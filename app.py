"""Homestead Planner — FastAPI web app entrypoint."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from homestead.db.core import init_db
from homestead.routes import (
    auth,
    batches,
    bulk_import,
    customers,
    eggs,
    farm_ops,
    harvest_picking,
    health,
    herds,
    notes,
    preorders_pickup,
    radar,
    settings,
)
from homestead.web import BASE, _LoginRedirect, templates
from shared.demo import DemoModeMiddleware, HOMESTEAD_BLOCKED_RULES, HOMESTEAD_DEMO_COOKIE
from shared.runtime_mode import RuntimeModeMiddleware
from shared.web import RevalidatingStatic, mount_shared_static


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(title="Homestead Planner", lifespan=lifespan)
app.add_middleware(RuntimeModeMiddleware, redirect_fallback="/")
app.add_middleware(
    DemoModeMiddleware,
    app_name="homestead",
    cookie_name=HOMESTEAD_DEMO_COOKIE,
    blocked_rules=HOMESTEAD_BLOCKED_RULES,
    redirect_fallback="/",
)
app.mount("/static", RevalidatingStatic(directory=BASE / "static"), name="static")
mount_shared_static(app, templates)


@app.exception_handler(_LoginRedirect)
def _on_login_redirect(_, __):
    return RedirectResponse("/login", status_code=303)


for _router in (
    auth.router,
    radar.router,
    bulk_import.router,
    batches.router,
    harvest_picking.router,
    customers.router,
    preorders_pickup.router,
    eggs.router,
    herds.router,
    health.router,
    notes.router,
    farm_ops.router,
    settings.router,
):
    app.include_router(_router)
