"""Animal health, withdrawal hold, and breeding event POST routes."""

from fastapi import APIRouter, Depends, Form, HTTPException
from fastapi.responses import RedirectResponse

from homestead.db.health import (
    add_health_event,
    delete_health_event,
    toggle_health_event_completed,
)
from homestead.web import current_user
from shared.web import safe_redirect

router = APIRouter()


def _require_health_manage(user: dict) -> None:
    if (user.get("role") or "owner") not in ("owner", "manager"):
        raise HTTPException(
            status_code=403,
            detail="Only owners and managers can modify health and breeding events.",
        )


def _opt_int(raw: str | None) -> int | None:
    clean = str(raw or "").strip()
    if not clean:
        return None
    try:
        val = int(clean)
        return val if val > 0 else None
    except ValueError:
        return None


def _parse_int(raw: str | None, default: int = 0) -> int:
    clean = str(raw or "").strip()
    if not clean:
        return default
    try:
        return int(clean)
    except ValueError:
        return default


def _parse_float(raw: str | None, default: float = 0.0) -> float:
    clean = str(raw or "").strip()
    if not clean:
        return default
    try:
        return float(clean)
    except ValueError:
        return default


@router.post("/health-events/add")
def health_event_add(
    event_date: str = Form(""),
    event_type: str = Form("medication"),
    title: str = Form(""),
    target_scope: str = Form(""),
    batch_id: str = Form(""),
    herd_id: str = Form(""),
    animal_id: str = Form(""),
    sire_animal_id: str = Form(""),
    layer_species: str = Form(""),
    dosage: str = Form(""),
    meat_withdrawal_days: str = Form("0"),
    egg_milk_withdrawal_days: str = Form("0"),
    gestation_days: str = Form("0"),
    due_date: str = Form(""),
    vet_or_administered_by: str = Form(""),
    cost: str = Form("0"),
    notes: str = Form(""),
    next_url: str = Form("/"),
    user: dict = Depends(current_user),
) -> RedirectResponse:
    _require_health_manage(user)
    try:
        add_health_event(
            user["id"],
            event_date=event_date,
            event_type=event_type,
            title=title,
            target_scope=target_scope,
            batch_id=_opt_int(batch_id),
            herd_id=_opt_int(herd_id),
            animal_id=_opt_int(animal_id),
            sire_animal_id=_opt_int(sire_animal_id),
            layer_species=layer_species,
            dosage=dosage,
            meat_withdrawal_days=_parse_int(meat_withdrawal_days, 0),
            egg_milk_withdrawal_days=_parse_int(egg_milk_withdrawal_days, 0),
            gestation_days=_parse_int(gestation_days, 0),
            due_date=due_date,
            vet_or_administered_by=vet_or_administered_by,
            cost=_parse_float(cost, 0.0),
            notes=notes,
        )
    except ValueError as exc:
        return safe_redirect(next_url, fallback="/", msg=str(exc))
    return safe_redirect(next_url, fallback="/", msg="Health event saved.")


@router.post("/health-events/{event_id}/complete")
def health_event_complete(
    event_id: int,
    completed: str = Form("1"),
    next_url: str = Form("/"),
    user: dict = Depends(current_user),
) -> RedirectResponse:
    _require_health_manage(user)
    is_done = str(completed or "").strip().lower() in ("1", "true", "on", "yes")
    ok = toggle_health_event_completed(user["id"], event_id, completed=is_done)
    if not ok:
        raise HTTPException(status_code=404, detail="Health event not found.")
    msg = "Event marked complete." if is_done else "Event reopened."
    return safe_redirect(next_url, fallback="/", msg=msg)


@router.post("/health-events/{event_id}/delete")
def health_event_delete(
    event_id: int,
    next_url: str = Form("/"),
    user: dict = Depends(current_user),
) -> RedirectResponse:
    _require_health_manage(user)
    ok = delete_health_event(user["id"], event_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Health event not found.")
    return safe_redirect(next_url, fallback="/", msg="Health event deleted.")
