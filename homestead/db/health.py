"""Animal health treatments, withdrawal holds, and breeding/due-date events."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from urllib.parse import quote_plus

from homestead.db.core import get_db_connection
from homestead.db.herds import normalize_herd_species
from shared.tz import local_today, local_today_iso

HEALTH_EVENT_TYPES = (
    ("medication", "Medication / Antibiotic", "red"),
    ("deworming", "Deworming / Parasite", "amber"),
    ("vaccination", "Vaccination", "blue"),
    ("breeding", "Breeding / Service", "green"),
    ("birth", "Birth / Farrowing / Kidding", "green"),
    ("vet_visit", "Vet Visit / Checkup", "blue"),
    ("hoof_dental", "Hoof / Dental / Care", "gray"),
    ("injury_illness", "Injury / Illness", "red"),
    ("other", "Other Health Note", "gray"),
)

HEALTH_EVENT_LABELS: dict[str, str] = {k: label for k, label, _ in HEALTH_EVENT_TYPES}
HEALTH_EVENT_PILLS: dict[str, str] = {k: pill for k, _, pill in HEALTH_EVENT_TYPES}

DEFAULT_GESTATION_DAYS: dict[str, int] = {
    "pig": 114,
    "goat": 150,
    "sheep": 147,
    "cattle": 283,
    "alpaca": 345,
}

_VALID_SCOPES = ("batch", "herd", "animal", "layers", "other")


def normalize_health_event_type(raw: str | None) -> str:
    """Normalize a health event type key, falling back to 'other'."""
    clean = str(raw or "").strip().lower()
    if clean in HEALTH_EVENT_LABELS:
        return clean
    return "other"


def _parse_iso_date(raw: str | None) -> date | None:
    clean = str(raw or "").strip()[:10]
    if not clean:
        return None
    try:
        return date.fromisoformat(clean)
    except ValueError:
        return None


def _opt_pos_int(raw: object) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        iv = int(raw)
        return iv if iv > 0 else None
    except (TypeError, ValueError):
        return None


def _event_target_url(event: dict) -> str:
    if event.get("batch_id"):
        return f"/batches/{int(event['batch_id'])}"
    if event.get("herd_id"):
        return f"/herds?herd_id={int(event['herd_id'])}&tab=health"
    if event.get("target_scope") == "layers":
        sp = str(event.get("layer_species") or "").strip()
        return f"/eggs?species={quote_plus(sp)}" if sp else "/eggs"
    return "/"


def add_health_event(
    user_id: int,
    *,
    event_date: str = "",
    event_type: str = "medication",
    title: str,
    target_scope: str = "",
    batch_id: int | None = None,
    herd_id: int | None = None,
    animal_id: int | None = None,
    sire_animal_id: int | None = None,
    layer_species: str = "",
    dosage: str = "",
    meat_withdrawal_days: int = 0,
    egg_milk_withdrawal_days: int = 0,
    gestation_days: int = 0,
    due_date: str = "",
    completed: bool = False,
    vet_or_administered_by: str = "",
    cost: float = 0.0,
    notes: str = "",
) -> int:
    """Create an animal health, withdrawal, or breeding event owned by user_id."""
    uid = int(user_id)
    clean_title = str(title or "").strip()[:160]
    if not clean_title:
        raise ValueError("Title is required.")

    ed_str = str(event_date or "").strip()[:10] or local_today_iso()
    ed = _parse_iso_date(ed_str)
    if ed is None:
        raise ValueError("Invalid event date.")
    ed_str = ed.isoformat()

    etype = normalize_health_event_type(event_type)
    bid = _opt_pos_int(batch_id)
    hid = _opt_pos_int(herd_id)
    aid = _opt_pos_int(animal_id)
    sid = _opt_pos_int(sire_animal_id)
    clean_layer_sp = str(layer_species or "").strip().lower()[:60]

    m_days = max(0, int(meat_withdrawal_days or 0))
    meat_clear_date = (ed + timedelta(days=m_days)).isoformat() if m_days > 0 else ""

    em_days = max(0, int(egg_milk_withdrawal_days or 0))
    egg_milk_clear_date = (ed + timedelta(days=em_days)).isoformat() if em_days > 0 else ""

    eff_gest = max(0, int(gestation_days or 0))
    clean_due = str(due_date or "").strip()[:10]
    if clean_due:
        parsed_due = _parse_iso_date(clean_due)
        if parsed_due is None:
            raise ValueError("Invalid due date.")
        clean_due = parsed_due.isoformat()

    cost_val = round(max(0.0, float(cost or 0.0)), 2)
    now_iso = datetime.utcnow().isoformat(timespec="seconds")

    with get_db_connection() as conn:
        herd_species = ""
        if bid is not None:
            row = conn.execute(
                "SELECT id FROM batches WHERE id = ? AND user_id = ?",
                (bid, uid),
            ).fetchone()
            if not row:
                raise ValueError("Batch not found.")

        if hid is not None:
            h_row = conn.execute(
                "SELECT id, species FROM herds WHERE id = ? AND user_id = ?",
                (hid, uid),
            ).fetchone()
            if not h_row:
                raise ValueError("Herd not found.")
            herd_species = normalize_herd_species(h_row["species"])

        if aid is not None:
            a_row = conn.execute(
                "SELECT id, herd_id FROM herd_animals WHERE id = ? AND user_id = ?",
                (aid, uid),
            ).fetchone()
            if not a_row:
                raise ValueError("Animal not found.")
            if hid is None:
                hid = int(a_row["herd_id"])
                h_row = conn.execute(
                    "SELECT species FROM herds WHERE id = ? AND user_id = ?",
                    (hid, uid),
                ).fetchone()
                if h_row:
                    herd_species = normalize_herd_species(h_row["species"])

        if sid is not None:
            s_row = conn.execute(
                "SELECT id FROM herd_animals WHERE id = ? AND user_id = ?",
                (sid, uid),
            ).fetchone()
            if not s_row:
                raise ValueError("Sire animal not found.")

        raw_scope = str(target_scope or "").strip().lower()
        if raw_scope in _VALID_SCOPES:
            scope = raw_scope
        elif bid is not None:
            scope = "batch"
        elif aid is not None:
            scope = "animal"
        elif hid is not None:
            scope = "herd"
        elif clean_layer_sp:
            scope = "layers"
        else:
            scope = "other"

        if etype == "breeding" and not clean_due:
            if eff_gest <= 0 and herd_species:
                eff_gest = int(DEFAULT_GESTATION_DAYS.get(herd_species, 0))
            if eff_gest > 0:
                clean_due = (ed + timedelta(days=eff_gest)).isoformat()

        cur = conn.execute(
            """
            INSERT INTO animal_health_events (
                user_id, event_date, event_type, target_scope,
                batch_id, herd_id, animal_id, sire_animal_id, layer_species,
                title, dosage,
                meat_withdrawal_days, meat_clear_date,
                egg_milk_withdrawal_days, egg_milk_clear_date,
                gestation_days, due_date, completed,
                vet_or_administered_by, cost, notes, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                ed_str,
                etype,
                scope,
                bid,
                hid,
                aid,
                sid,
                clean_layer_sp,
                clean_title,
                str(dosage or "").strip()[:120],
                m_days,
                meat_clear_date,
                em_days,
                egg_milk_clear_date,
                eff_gest,
                clean_due,
                1 if completed else 0,
                str(vet_or_administered_by or "").strip()[:120],
                cost_val,
                str(notes or "").strip(),
                now_iso,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def toggle_health_event_completed(
    user_id: int, event_id: int, completed: bool = True
) -> bool:
    """Mark a health or breeding event completed or open."""
    with get_db_connection() as conn:
        cur = conn.execute(
            "UPDATE animal_health_events SET completed = ? WHERE id = ? AND user_id = ?",
            (1 if completed else 0, int(event_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_health_event(user_id: int, event_id: int) -> bool:
    """Delete an owned health or breeding event."""
    with get_db_connection() as conn:
        cur = conn.execute(
            "DELETE FROM animal_health_events WHERE id = ? AND user_id = ?",
            (int(event_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def list_health_events(
    user_id: int,
    *,
    batch_id: int | None = None,
    herd_id: int | None = None,
    animal_id: int | None = None,
    layer_species: str | None = None,
    on_date: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """List enriched health, withdrawal, and breeding events."""
    uid = int(user_id)
    check_dt = _parse_iso_date(on_date) or local_today()
    clauses = ["e.user_id = ?"]
    params: list[object] = [uid]

    if batch_id is not None:
        clauses.append("e.batch_id = ?")
        params.append(int(batch_id))
    if herd_id is not None:
        clauses.append("e.herd_id = ?")
        params.append(int(herd_id))
    if animal_id is not None:
        clauses.append("e.animal_id = ?")
        params.append(int(animal_id))
    if layer_species is not None:
        sp = str(layer_species).strip()
        if sp:
            clauses.append(
                "e.target_scope = 'layers' AND (e.layer_species = '' OR LOWER(e.layer_species) = LOWER(?))"
            )
            params.append(sp)
        else:
            clauses.append("e.target_scope = 'layers'")

    where_sql = " AND ".join(clauses)
    params.append(max(1, int(limit or 200)))

    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT e.*,
                   b.name AS batch_name,
                   h.name AS herd_name,
                   a.name AS animal_name,
                   s.name AS sire_name
            FROM animal_health_events e
            LEFT JOIN batches b ON b.id = e.batch_id AND b.user_id = e.user_id
            LEFT JOIN herds h ON h.id = e.herd_id AND h.user_id = e.user_id
            LEFT JOIN herd_animals a ON a.id = e.animal_id AND a.user_id = e.user_id
            LEFT JOIN herd_animals s ON s.id = e.sire_animal_id AND s.user_id = e.user_id
            WHERE {where_sql}
            ORDER BY e.event_date DESC, e.id DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()

    out: list[dict] = []
    for row in rows:
        r = dict(row)
        etype = normalize_health_event_type(r.get("event_type"))
        batch_name = str(r.get("batch_name") or "")
        herd_name = str(r.get("herd_name") or "")
        animal_name = str(r.get("animal_name") or "")
        sire_name = str(r.get("sire_name") or "")
        layer_sp = str(r.get("layer_species") or "").strip()
        scope = str(r.get("target_scope") or "").strip().lower()

        if animal_name:
            target_label = f"{animal_name} ({herd_name})" if herd_name else animal_name
        elif batch_name:
            target_label = batch_name
        elif herd_name:
            target_label = herd_name
        elif scope == "layers":
            target_label = f"Layers ({layer_sp.title()})" if layer_sp else "Laying Flock"
        else:
            target_label = "Farm"

        meat_clear = str(r.get("meat_clear_date") or "").strip()[:10]
        meat_clear_dt = _parse_iso_date(meat_clear)
        meat_hold_active = bool(meat_clear_dt and check_dt < meat_clear_dt)
        meat_days_left = (meat_clear_dt - check_dt).days if meat_hold_active else 0

        em_clear = str(r.get("egg_milk_clear_date") or "").strip()[:10]
        em_clear_dt = _parse_iso_date(em_clear)
        em_hold_active = bool(em_clear_dt and check_dt < em_clear_dt)
        em_days_left = (em_clear_dt - check_dt).days if em_hold_active else 0

        due_str = str(r.get("due_date") or "").strip()[:10]
        due_dt = _parse_iso_date(due_str)
        due_days_away = (due_dt - check_dt).days if due_dt else None

        out.append(
            {
                "id": int(r["id"]),
                "user_id": int(r["user_id"]),
                "event_date": str(r.get("event_date") or ""),
                "event_type": etype,
                "event_type_label": HEALTH_EVENT_LABELS.get(etype, "Other Health Note"),
                "event_type_pill": HEALTH_EVENT_PILLS.get(etype, "gray"),
                "target_scope": scope,
                "batch_id": int(r["batch_id"]) if r.get("batch_id") else None,
                "batch_name": batch_name,
                "herd_id": int(r["herd_id"]) if r.get("herd_id") else None,
                "herd_name": herd_name,
                "animal_id": int(r["animal_id"]) if r.get("animal_id") else None,
                "animal_name": animal_name,
                "sire_animal_id": int(r["sire_animal_id"]) if r.get("sire_animal_id") else None,
                "sire_name": sire_name,
                "layer_species": layer_sp,
                "target_label": target_label,
                "title": str(r.get("title") or ""),
                "dosage": str(r.get("dosage") or ""),
                "meat_withdrawal_days": int(r.get("meat_withdrawal_days") or 0),
                "meat_clear_date": meat_clear,
                "meat_hold_active": meat_hold_active,
                "meat_days_left": meat_days_left,
                "egg_milk_withdrawal_days": int(r.get("egg_milk_withdrawal_days") or 0),
                "egg_milk_clear_date": em_clear,
                "egg_milk_hold_active": em_hold_active,
                "egg_milk_days_left": em_days_left,
                "gestation_days": int(r.get("gestation_days") or 0),
                "due_date": due_str,
                "completed": bool(r.get("completed", 0)),
                "due_days_away": due_days_away,
                "vet_or_administered_by": str(r.get("vet_or_administered_by") or ""),
                "cost": round(float(r.get("cost") or 0.0), 2),
                "notes": str(r.get("notes") or ""),
                "created_at": str(r.get("created_at") or ""),
            }
        )
    return out


def _summarize_withdrawal(
    active_events: list[dict], *, check_meat: bool, check_egg_milk: bool
) -> dict:
    if not active_events:
        return {
            "has_active_hold": False,
            "clear_date": "",
            "days_remaining": 0,
            "summary_titles": "",
            "active_events": [],
        }
    clear_dates: list[str] = []
    days_list: list[int] = []
    for e in active_events:
        if check_meat and e["meat_hold_active"]:
            clear_dates.append(e["meat_clear_date"])
            days_list.append(int(e["meat_days_left"]))
        if check_egg_milk and e["egg_milk_hold_active"]:
            clear_dates.append(e["egg_milk_clear_date"])
            days_list.append(int(e["egg_milk_days_left"]))
    titles = list(dict.fromkeys(e["title"] for e in active_events if e.get("title")))
    return {
        "has_active_hold": True,
        "clear_date": max(clear_dates) if clear_dates else "",
        "days_remaining": max(days_list) if days_list else 0,
        "summary_titles": ", ".join(titles),
        "active_events": active_events,
    }


def get_batch_withdrawal_status(
    user_id: int, batch_id: int, *, on_date: str | None = None
) -> dict:
    """Return active meat withdrawal hold status for a batch."""
    events = list_health_events(
        user_id, batch_id=int(batch_id), on_date=on_date, limit=500
    )
    active = [e for e in events if e["meat_hold_active"]]
    return _summarize_withdrawal(active, check_meat=True, check_egg_milk=False)


def get_herd_withdrawal_status(
    user_id: int, herd_id: int, *, on_date: str | None = None
) -> dict:
    """Return active meat or egg/milk withdrawal hold status for a herd."""
    events = list_health_events(
        user_id, herd_id=int(herd_id), on_date=on_date, limit=500
    )
    active = [e for e in events if e["meat_hold_active"] or e["egg_milk_hold_active"]]
    return _summarize_withdrawal(active, check_meat=True, check_egg_milk=True)


def get_layer_withdrawal_status(
    user_id: int, species: str | None = None, *, on_date: str | None = None
) -> dict:
    """Return active egg/milk withdrawal hold status for laying flocks."""
    events = list_health_events(
        user_id,
        layer_species=species if species is not None else "",
        on_date=on_date,
        limit=500,
    )
    active = [e for e in events if e["egg_milk_hold_active"]]
    return _summarize_withdrawal(active, check_meat=False, check_egg_milk=True)


def get_farm_health_radar(
    user_id: int, *, horizon_days: int = 21, on_date: str | None = None
) -> dict:
    """Aggregate active withdrawal holds, upcoming/overdue due dates, and iCal events."""
    events = list_health_events(user_id, on_date=on_date, limit=1000)
    active_withdrawals: list[dict] = []
    upcoming_due: list[dict] = []
    ics_events: list[dict] = []

    for e in events:
        target_url = _event_target_url(e)
        meat_active = bool(e["meat_hold_active"])
        em_active = bool(e["egg_milk_hold_active"])

        if meat_active or em_active:
            if meat_active and em_active:
                hold_kind = "Meat & Egg/Milk"
                eff_clear = max(e["meat_clear_date"], e["egg_milk_clear_date"])
                days_rem = max(int(e["meat_days_left"]), int(e["egg_milk_days_left"]))
            elif meat_active:
                hold_kind = "Meat"
                eff_clear = e["meat_clear_date"]
                days_rem = int(e["meat_days_left"])
            else:
                hold_kind = "Egg & Milk"
                eff_clear = e["egg_milk_clear_date"]
                days_rem = int(e["egg_milk_days_left"])

            item = dict(e)
            item.update(
                {
                    "hold_kind": hold_kind,
                    "effective_clear_date": eff_clear,
                    "days_remaining": days_rem,
                    "target_url": target_url,
                }
            )
            active_withdrawals.append(item)

            if meat_active:
                clear_dt = _parse_iso_date(e["meat_clear_date"])
                if clear_dt is not None:
                    desc_parts = [f"Meat withdrawal clears for {e['target_label']}."]
                    if e["dosage"]:
                        desc_parts.append(f"Dosage: {e['dosage']}")
                    if e["notes"]:
                        desc_parts.append(e["notes"])
                    ics_events.append(
                        {
                            "uid_seed": f"health-meat-clear-{e['id']}-{e['meat_clear_date']}",
                            "summary": f"{e['target_label']}: {e['title']} (Meat clear)",
                            "date": clear_dt,
                            "description": " ".join(desc_parts),
                        }
                    )
            if em_active:
                clear_dt = _parse_iso_date(e["egg_milk_clear_date"])
                if clear_dt is not None:
                    desc_parts = [f"Egg/milk withdrawal clears for {e['target_label']}."]
                    if e["dosage"]:
                        desc_parts.append(f"Dosage: {e['dosage']}")
                    if e["notes"]:
                        desc_parts.append(e["notes"])
                    ics_events.append(
                        {
                            "uid_seed": f"health-eggmilk-clear-{e['id']}-{e['egg_milk_clear_date']}",
                            "summary": f"{e['target_label']}: {e['title']} (Egg/milk clear)",
                            "date": clear_dt,
                            "description": " ".join(desc_parts),
                        }
                    )

        if not e["completed"] and e["due_date"] and e["due_days_away"] is not None:
            d_away = int(e["due_days_away"])
            if d_away <= int(horizon_days):
                if d_away == 0:
                    badge = "Today"
                elif d_away < 0:
                    badge = f"{abs(d_away)}d overdue"
                else:
                    badge = f"In {d_away}d"
                due_item = dict(e)
                due_item.update({"badge": badge, "target_url": target_url})
                upcoming_due.append(due_item)

            due_dt = _parse_iso_date(e["due_date"])
            if due_dt is not None:
                desc_parts = [f"{e['event_type_label']} due for {e['target_label']}."]
                if e["sire_name"]:
                    desc_parts.append(f"Sire: {e['sire_name']}")
                if e["notes"]:
                    desc_parts.append(e["notes"])
                ics_events.append(
                    {
                        "uid_seed": f"health-due-{e['id']}-{e['due_date']}",
                        "summary": f"{e['target_label']}: {e['title']} (Due)",
                        "date": due_dt,
                        "description": " ".join(desc_parts),
                    }
                )

    active_withdrawals.sort(key=lambda x: (x["effective_clear_date"], int(x["id"])))
    upcoming_due.sort(key=lambda x: (x["due_date"], int(x["id"])))
    ics_events.sort(key=lambda x: (x["date"], x["uid_seed"]))

    return {
        "active_withdrawals": active_withdrawals,
        "upcoming_due": upcoming_due,
        "ics_events": ics_events,
    }
