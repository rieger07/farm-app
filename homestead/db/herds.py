"""Perennial herds (breeding pigs, fiber alpacas), named animals, and grain/hay feed logs."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from homestead.db.core import get_db_connection
from homestead.db.fiber import (
    fiber_grade_label,
    fleece_factor_labels,
    get_alpaca_color_code,
    get_alpaca_color_hex,
    normalize_fiber_grade,
    normalize_fleece_factors,
    parse_fleece_factors,
)
from shared.bridge import delete_ledger_entry
from shared.tz import local_today, local_today_iso

HERD_TYPES = ("breeding", "fiber", "companion", "other")
HERD_SPECIES = ("pig", "alpaca", "goat", "sheep", "cattle", "other")
HERD_FEED_CATEGORIES = ("grain", "hay", "supplement")
HERD_FEED_UNITS = ("bags", "bales", "lbs")
ANIMAL_PURPOSES = ("breeding", "fiber", "pet", "guardian", "other")
ANIMAL_PURPOSE_LABELS = {
    "breeding": "Breeding",
    "fiber": "Fiber",
    "pet": "Pet / Companion",
    "guardian": "Guardian",
    "other": "Other",
}
_UNSET = object()


def normalize_animal_purpose(raw: str | None) -> str:
    clean = str(raw or "").strip().lower()
    if clean == "companion":
        return "pet"
    if clean in ANIMAL_PURPOSES:
        return clean
    return ""


def animal_purpose_label(raw: str | None) -> str:
    return ANIMAL_PURPOSE_LABELS.get(normalize_animal_purpose(raw), "")


def normalize_herd_species(raw: str | None) -> str:
    clean = str(raw or "").strip().lower()
    if clean in HERD_SPECIES:
        return clean
    if any(k in clean for k in ("pig", "swine", "hog", "kunekune", "boar", "sow")):
        return "pig"
    if "alpaca" in clean or "llama" in clean:
        return "alpaca"
    if "goat" in clean:
        return "goat"
    if "sheep" in clean or "lamb" in clean:
        return "sheep"
    if any(k in clean for k in ("cattle", "cow", "steer", "calf")):
        return "cattle"
    return "other"


def normalize_herd_type(raw: str | None, species: str = "pig") -> str:
    clean = str(raw or "").strip().lower()
    if clean in HERD_TYPES:
        return clean
    return "fiber" if normalize_herd_species(species) == "alpaca" else "breeding"


def normalize_herd_feed_category(raw: str | None) -> str:
    clean = str(raw or "").strip().lower()
    if clean in ("hay", "forage", "bale", "bales"):
        return "hay"
    if clean in ("supplement", "minerals", "mineral", "grit", "salt"):
        return "supplement"
    return "grain"


def normalize_herd_feed_unit(raw: str | None, category: str = "grain") -> str:
    clean = str(raw or "").strip().lower()
    if clean in ("bale", "bales"):
        return "bales"
    if clean in ("lb", "lbs", "pound", "pounds"):
        return "lbs"
    if clean in ("bag", "bags"):
        return "bags"
    return "bales" if normalize_herd_feed_category(category) == "hay" else "bags"


def herd_species_label(species: str) -> str:
    return {
        "pig": "Pigs",
        "alpaca": "Alpacas",
        "goat": "Goats",
        "sheep": "Sheep",
        "cattle": "Cattle",
    }.get(species, "Livestock")


def list_herds(user_id: int, include_inactive: bool = False) -> list[dict]:
    """List perennial herds enriched with active roster counts and YTD / 12-mo feed KPIs."""
    uid = int(user_id)
    today = local_today()
    ytd_prefix = f"{today.year}-"
    cutoff_12m = (today - timedelta(days=365)).isoformat()

    with get_db_connection() as conn:
        active_clause = "" if include_inactive else " AND active = 1"
        herd_rows = conn.execute(
            f"""
            SELECT * FROM herds
            WHERE user_id = ?{active_clause}
            ORDER BY active DESC, id ASC
            """,
            (uid,),
        ).fetchall()
        if not herd_rows:
            return []

        animal_rows = conn.execute(
            "SELECT herd_id, active FROM herd_animals WHERE user_id = ?",
            (uid,),
        ).fetchall()
        feed_rows = conn.execute(
            """
            SELECT herd_id, feed_date, feed_category, quantity, unit, weight_lbs, cost_total
            FROM herd_feed_logs
            WHERE user_id = ?
            """,
            (uid,),
        ).fetchall()

    counts_by_herd: dict[int, dict[str, int]] = {}
    for a in animal_rows:
        hid = int(a["herd_id"])
        acc = counts_by_herd.setdefault(hid, {"active": 0, "total": 0})
        acc["total"] += 1
        if int(a["active"] or 0):
            acc["active"] += 1

    feed_stats: dict[int, dict[str, float]] = {}
    for f in feed_rows:
        hid = int(f["herd_id"])
        st = feed_stats.setdefault(
            hid,
            {
                "ytd_feed_cost": 0.0,
                "trailing_12m_cost": 0.0,
                "ytd_grain_cost": 0.0,
                "ytd_hay_cost": 0.0,
                "ytd_supp_cost": 0.0,
                "ytd_grain_bags": 0.0,
                "ytd_hay_bales": 0.0,
                "ytd_weight_lbs": 0.0,
            },
        )
        fdate = str(f["feed_date"] or "")[:10]
        cost = float(f["cost_total"] or 0.0)
        qty = float(f["quantity"] or 0.0)
        lbs = float(f["weight_lbs"] or 0.0)
        cat = normalize_herd_feed_category(f["feed_category"])
        unit = normalize_herd_feed_unit(f["unit"], cat)
        if fdate >= cutoff_12m:
            st["trailing_12m_cost"] += cost
        if fdate.startswith(ytd_prefix):
            st["ytd_feed_cost"] += cost
            st["ytd_weight_lbs"] += lbs
            if cat == "hay":
                st["ytd_hay_cost"] += cost
                if unit == "bales":
                    st["ytd_hay_bales"] += qty
            elif cat == "supplement":
                st["ytd_supp_cost"] += cost
            else:
                st["ytd_grain_cost"] += cost
                if unit == "bags":
                    st["ytd_grain_bags"] += qty

    out: list[dict] = []
    for r in herd_rows:
        d = dict(r)
        hid = int(d["id"])
        cnt = counts_by_herd.get(hid, {"active": 0, "total": 0})
        st = feed_stats.get(
            hid,
            {
                "ytd_feed_cost": 0.0,
                "trailing_12m_cost": 0.0,
                "ytd_grain_cost": 0.0,
                "ytd_hay_cost": 0.0,
                "ytd_supp_cost": 0.0,
                "ytd_grain_bags": 0.0,
                "ytd_hay_bales": 0.0,
                "ytd_weight_lbs": 0.0,
            },
        )
        eff_head = cnt["active"] if cnt["total"] > 0 else max(0, int(d.get("head_count") or 0))
        ytd_cost = round(st["ytd_feed_cost"], 2)
        t12_cost = round(st["trailing_12m_cost"], 2)
        d.update(
            {
                "id": hid,
                "active": bool(d.get("active", 1)),
                "species": normalize_herd_species(d.get("species")),
                "species_label": herd_species_label(normalize_herd_species(d.get("species"))),
                "herd_type": normalize_herd_type(d.get("herd_type"), str(d.get("species") or "")),
                "active_animal_count": cnt["active"],
                "total_animal_count": cnt["total"],
                "effective_head_count": eff_head,
                "ytd_feed_cost": ytd_cost,
                "trailing_12m_cost": t12_cost,
                "ytd_grain_cost": round(st["ytd_grain_cost"], 2),
                "ytd_hay_cost": round(st["ytd_hay_cost"], 2),
                "ytd_supp_cost": round(st["ytd_supp_cost"], 2),
                "ytd_grain_bags": round(st["ytd_grain_bags"], 2),
                "ytd_hay_bales": round(st["ytd_hay_bales"], 2),
                "ytd_weight_lbs": round(st["ytd_weight_lbs"], 1),
                "cost_per_head_ytd": round(ytd_cost / eff_head, 2) if eff_head > 0 else 0.0,
                "trailing_12m_per_head": round(t12_cost / eff_head, 2) if eff_head > 0 else 0.0,
            }
        )
        out.append(d)
    return out


def get_herd(user_id: int, herd_id: int) -> dict | None:
    for h in list_herds(user_id, include_inactive=True):
        if int(h["id"]) == int(herd_id):
            return h
    return None


def save_herd(
    user_id: int,
    name: str,
    species: str = "pig",
    herd_type: str = "breeding",
    head_count: int = 0,
    notes: str = "",
    herd_id: int | None = None,
    active: bool = True,
) -> int:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Herd name is required.")
    sp = normalize_herd_species(species)
    htype = normalize_herd_type(herd_type, sp)
    hcount = max(0, int(head_count or 0))
    now_iso = datetime.utcnow().isoformat(timespec="seconds")

    with get_db_connection() as conn:
        if herd_id:
            cur = conn.execute(
                """
                UPDATE herds
                SET name = ?, species = ?, herd_type = ?, head_count = ?, active = ?, notes = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    clean_name[:120],
                    sp,
                    htype,
                    hcount,
                    1 if active else 0,
                    str(notes or "").strip(),
                    int(herd_id),
                    int(user_id),
                ),
            )
            conn.commit()
            if cur.rowcount == 0:
                raise ValueError("Herd not found.")
            return int(herd_id)
        cur = conn.execute(
            """
            INSERT INTO herds (user_id, name, species, herd_type, head_count, active, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(user_id),
                clean_name[:120],
                sp,
                htype,
                hcount,
                1 if active else 0,
                str(notes or "").strip(),
                now_iso,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def delete_herd(user_id: int, herd_id: int) -> bool:
    uid = int(user_id)
    hid = int(herd_id)
    with get_db_connection() as conn:
        outs = conn.execute(
            """
            SELECT fo.ledger_entry_id
            FROM fiber_lot_outputs fo
            JOIN fiber_mill_lots ml ON ml.id = fo.lot_id
            WHERE ml.herd_id = ? AND ml.user_id = ? AND fo.ledger_entry_id IS NOT NULL
            """,
            (hid, uid),
        ).fetchall()
        for o in outs:
            delete_ledger_entry(int(o["ledger_entry_id"]), conn=conn)
        conn.execute(
            """
            UPDATE batches SET dam_animal_id = NULL
            WHERE user_id = ? AND dam_animal_id IN (
                SELECT id FROM herd_animals WHERE user_id = ? AND herd_id = ?
            )
            """,
            (uid, uid, hid),
        )
        conn.execute(
            """
            UPDATE batches SET sire_animal_id = NULL
            WHERE user_id = ? AND sire_animal_id IN (
                SELECT id FROM herd_animals WHERE user_id = ? AND herd_id = ?
            )
            """,
            (uid, uid, hid),
        )
        conn.execute(
            """
            UPDATE herd_animals SET dam_animal_id = NULL
            WHERE user_id = ? AND dam_animal_id IN (
                SELECT id FROM herd_animals WHERE user_id = ? AND herd_id = ?
            )
            """,
            (uid, uid, hid),
        )
        conn.execute(
            """
            UPDATE herd_animals SET sire_animal_id = NULL
            WHERE user_id = ? AND sire_animal_id IN (
                SELECT id FROM herd_animals WHERE user_id = ? AND herd_id = ?
            )
            """,
            (uid, uid, hid),
        )
        conn.execute(
            "DELETE FROM animal_health_events WHERE user_id = ? AND herd_id = ?",
            (uid, hid),
        )
        conn.execute(
            "UPDATE batches SET source_herd_id = NULL WHERE user_id = ? AND source_herd_id = ?",
            (uid, hid),
        )
        cur = conn.execute(
            "DELETE FROM herds WHERE id = ? AND user_id = ?",
            (hid, uid),
        )
        conn.commit()
        return cur.rowcount > 0


def _validate_animal_parents(
    conn,
    user_id: int,
    animal_id: int | None,
    dam_animal_id: int | None,
    sire_animal_id: int | None,
) -> tuple[int | None, int | None]:
    """Validate cross-herd parent ownership and reject self/circular ancestry."""
    uid = int(user_id)
    aid = int(animal_id) if animal_id else None
    dam = int(dam_animal_id) if dam_animal_id else None
    sire = int(sire_animal_id) if sire_animal_id else None

    if dam is not None and sire is not None and dam == sire:
        raise ValueError("Dam and Sire cannot be the same animal.")
    if aid is not None and (dam == aid or sire == aid):
        raise ValueError("An animal cannot be its own parent.")

    for label, pid in (("Dam", dam), ("Sire", sire)):
        if pid is None:
            continue
        row = conn.execute(
            "SELECT id FROM herd_animals WHERE id = ? AND user_id = ?",
            (pid, uid),
        ).fetchone()
        if not row:
            raise ValueError(f"{label} animal not found.")

    if aid is not None and (dam is not None or sire is not None):
        rows = conn.execute(
            "SELECT id, dam_animal_id, sire_animal_id FROM herd_animals WHERE user_id = ?",
            (uid,),
        ).fetchall()
        parents: dict[int, tuple[int | None, int | None]] = {
            int(r["id"]): (
                int(r["dam_animal_id"]) if r["dam_animal_id"] else None,
                int(r["sire_animal_id"]) if r["sire_animal_id"] else None,
            )
            for r in rows
        }
        parents[aid] = (dam, sire)
        stack: list[int] = [p for p in (dam, sire) if p is not None]
        visited: set[int] = set()
        while stack:
            cur_id = stack.pop()
            if cur_id == aid:
                raise ValueError("Circular lineage: an animal cannot be its own ancestor.")
            if cur_id in visited:
                continue
            visited.add(cur_id)
            p_dam, p_sire = parents.get(cur_id, (None, None))
            if p_dam is not None:
                stack.append(p_dam)
            if p_sire is not None:
                stack.append(p_sire)

    return dam, sire


def list_herd_animals(
    user_id: int, herd_id: int | None = None, include_inactive: bool = False
) -> list[dict]:
    uid = int(user_id)
    params: list = [uid]
    clauses = ["user_id = ?"]
    if herd_id is not None:
        clauses.append("herd_id = ?")
        params.append(int(herd_id))
    if not include_inactive:
        clauses.append("active = 1")
    where_sql = " AND ".join(clauses)
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT * FROM herd_animals
            WHERE {where_sql}
            ORDER BY active DESC, LOWER(name) ASC, id ASC
            """,
            tuple(params),
        ).fetchall()
        all_animal_rows = conn.execute(
            "SELECT id, name, herd_id FROM herd_animals WHERE user_id = ?",
            (uid,),
        ).fetchall()
        batch_rows = conn.execute(
            "SELECT id, name FROM batches WHERE user_id = ?",
            (uid,),
        ).fetchall()
    animal_lookup: dict[int, tuple[str, int]] = {
        int(ar["id"]): (str(ar["name"] or ""), int(ar["herd_id"]))
        for ar in all_animal_rows
    }
    batch_lookup: dict[int, str] = {
        int(br["id"]): str(br["name"] or "")
        for br in batch_rows
    }
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        clr = str(d.get("color") or "").strip()
        fgrade = normalize_fiber_grade(d.get("fiber_grade"))
        ffactors = normalize_fleece_factors(d.get("fleece_factors"))
        dam_id = int(d["dam_animal_id"]) if d.get("dam_animal_id") else None
        sire_id = int(d["sire_animal_id"]) if d.get("sire_animal_id") else None
        dam_ext = str(d.get("dam_external_name") or "").strip()
        sire_ext = str(d.get("sire_external_name") or "").strip()
        dam_info = animal_lookup.get(dam_id) if dam_id is not None else None
        sire_info = animal_lookup.get(sire_id) if sire_id is not None else None
        src_bid = int(d["source_batch_id"]) if d.get("source_batch_id") else None
        purpose = normalize_animal_purpose(d.get("animal_purpose"))
        d["color"] = clr
        d["color_code"] = get_alpaca_color_code(clr)
        d["color_hex"] = get_alpaca_color_hex(clr)
        d["fiber_grade"] = fgrade
        d["fiber_grade_label"] = fiber_grade_label(fgrade)
        d["fleece_factors"] = ffactors
        d["fleece_factor_list"] = parse_fleece_factors(ffactors)
        d["fleece_factor_labels"] = fleece_factor_labels(ffactors)
        d["dam_animal_id"] = dam_id
        d["sire_animal_id"] = sire_id
        d["dam_external_name"] = dam_ext
        d["sire_external_name"] = sire_ext
        d["dam_name"] = dam_info[0] if dam_info else dam_ext
        d["sire_name"] = sire_info[0] if sire_info else sire_ext
        d["dam_herd_id"] = dam_info[1] if dam_info else None
        d["sire_herd_id"] = sire_info[1] if sire_info else None
        d["source_batch_id"] = src_bid
        d["source_batch_name"] = batch_lookup.get(src_bid, "") if src_bid else ""
        d["animal_purpose"] = purpose
        d["animal_purpose_label"] = animal_purpose_label(purpose)
        d["retained_date"] = str(d.get("retained_date") or "").strip()
        out.append(d)
    return out


def save_herd_animal(
    user_id: int,
    herd_id: int,
    name: str,
    sex_role: str = "",
    color: str = "",
    fiber_grade: str = "",
    fleece_factors: str | list[str] | tuple[str, ...] = "",
    birth_year: int | None = None,
    notes: str = "",
    active: bool = True,
    animal_id: int | None = None,
    animal_purpose: str = "",
    dam_animal_id: int | None = None,
    sire_animal_id: int | None = None,
    dam_external_name: str = "",
    sire_external_name: str = "",
    source_batch_id: int | None | object = _UNSET,
    retained_date: str | object = _UNSET,
) -> int:
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Animal name is required.")
    yr_val = int(birth_year) if birth_year and 1900 <= int(birth_year) <= 2200 else None
    clean_grade = normalize_fiber_grade(fiber_grade)
    clean_factors = normalize_fleece_factors(fleece_factors)
    clean_purpose = normalize_animal_purpose(animal_purpose)
    clean_dam_ext = str(dam_external_name or "").strip()[:80]
    clean_sire_ext = str(sire_external_name or "").strip()[:80]
    now_iso = datetime.utcnow().isoformat(timespec="seconds")

    with get_db_connection() as conn:
        owned = conn.execute(
            "SELECT id FROM herds WHERE id = ? AND user_id = ?",
            (int(herd_id), int(user_id)),
        ).fetchone()
        if not owned:
            raise ValueError("Herd not found.")
        val_dam, val_sire = _validate_animal_parents(
            conn, user_id, animal_id, dam_animal_id, sire_animal_id
        )
        if animal_id:
            existing = conn.execute(
                """
                SELECT source_batch_id, retained_date FROM herd_animals
                WHERE id = ? AND herd_id = ? AND user_id = ?
                """,
                (int(animal_id), int(herd_id), int(user_id)),
            ).fetchone()
            if not existing:
                raise ValueError("Animal not found.")
            if source_batch_id is _UNSET:
                val_source_batch_id = (
                    int(existing["source_batch_id"])
                    if existing["source_batch_id"]
                    else None
                )
            else:
                val_source_batch_id = int(source_batch_id) if source_batch_id else None
            if retained_date is _UNSET:
                val_retained_date = str(existing["retained_date"] or "").strip()
            else:
                val_retained_date = str(retained_date or "").strip()[:10]
            cur = conn.execute(
                """
                UPDATE herd_animals
                SET name = ?, sex_role = ?, color = ?, fiber_grade = ?,
                    fleece_factors = ?, birth_year = ?, active = ?, notes = ?,
                    animal_purpose = ?, dam_animal_id = ?, sire_animal_id = ?,
                    dam_external_name = ?, sire_external_name = ?,
                    source_batch_id = ?, retained_date = ?
                WHERE id = ? AND herd_id = ? AND user_id = ?
                """,
                (
                    clean_name[:80],
                    str(sex_role or "").strip()[:40],
                    str(color or "").strip()[:60],
                    clean_grade,
                    clean_factors,
                    yr_val,
                    1 if active else 0,
                    str(notes or "").strip(),
                    clean_purpose,
                    val_dam,
                    val_sire,
                    clean_dam_ext,
                    clean_sire_ext,
                    val_source_batch_id,
                    val_retained_date,
                    int(animal_id),
                    int(herd_id),
                    int(user_id),
                ),
            )
            conn.commit()
            if cur.rowcount == 0:
                raise ValueError("Animal not found.")
            return int(animal_id)
        val_source_batch_id = (
            None
            if source_batch_id is _UNSET
            else (int(source_batch_id) if source_batch_id else None)
        )
        val_retained_date = (
            "" if retained_date is _UNSET else str(retained_date or "").strip()[:10]
        )
        cur = conn.execute(
            """
            INSERT INTO herd_animals (
                herd_id, user_id, name, sex_role, color, fiber_grade,
                fleece_factors, birth_year, active, notes, created_at,
                animal_purpose, dam_animal_id, sire_animal_id,
                dam_external_name, sire_external_name,
                source_batch_id, retained_date
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(herd_id),
                int(user_id),
                clean_name[:80],
                str(sex_role or "").strip()[:40],
                str(color or "").strip()[:60],
                clean_grade,
                clean_factors,
                yr_val,
                1 if active else 0,
                str(notes or "").strip(),
                now_iso,
                clean_purpose,
                val_dam,
                val_sire,
                clean_dam_ext,
                clean_sire_ext,
                val_source_batch_id,
                val_retained_date,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_batch_retained_animals(
    batch_id: int | None = None, user_id: int | None = None
) -> list[dict]:
    """List herd animals retained from livestock batches."""
    clauses = ["ha.source_batch_id IS NOT NULL"]
    params: list = []
    if batch_id is not None:
        clauses.append("ha.source_batch_id = ?")
        params.append(int(batch_id))
    if user_id is not None:
        clauses.append("ha.user_id = ?")
        params.append(int(user_id))
    where_sql = " AND ".join(clauses)
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT ha.*, h.name AS herd_name, h.species AS herd_species
            FROM herd_animals ha
            JOIN herds h ON h.id = ha.herd_id
            WHERE {where_sql}
            ORDER BY ha.retained_date ASC, ha.id ASC
            """,
            tuple(params),
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        d = dict(r)
        clr = str(d.get("color") or "").strip()
        fgrade = normalize_fiber_grade(d.get("fiber_grade"))
        purpose = normalize_animal_purpose(d.get("animal_purpose"))
        d["herd_name"] = str(d.get("herd_name") or "")
        d["herd_species"] = normalize_herd_species(d.get("herd_species"))
        d["animal_purpose"] = purpose
        d["animal_purpose_label"] = animal_purpose_label(purpose)
        d["color_code"] = get_alpaca_color_code(clr)
        d["fiber_grade_label"] = fiber_grade_label(fgrade)
        d["active"] = bool(d.get("active", 1))
        out.append(d)
    return out


def promote_batch_animals_to_herd(
    user_id: int,
    batch_id: int,
    target_herd_id: int | None,
    animals: list[dict],
    *,
    retained_date: str = "",
    new_herd_name: str = "",
    new_herd_species: str = "",
    new_herd_type: str = "",
) -> dict:
    """Promote one or more on-farm animals from a batch into a perennial herd."""
    uid = int(user_id)
    bid = int(batch_id)

    with get_db_connection() as conn:
        b_row = conn.execute(
            "SELECT * FROM batches WHERE id = ? AND user_id = ?",
            (bid, uid),
        ).fetchone()
    if not b_row:
        raise ValueError("Batch not found.")
    batch = dict(b_row)

    start_dt = date.fromisoformat(str(batch["start_date"]))
    if start_dt > local_today():
        raise ValueError("Cannot retain animals from a planned future batch before it starts.")

    cleaned: list[dict] = []
    for entry in animals or []:
        if not isinstance(entry, dict):
            continue
        ename = str(entry.get("name") or "").strip()
        if not ename:
            raise ValueError("Every retained animal must have a name.")
        cleaned.append(dict(entry, name=ename))
    if not cleaned:
        raise ValueError("Enter at least one animal to retain.")

    from homestead.scheduling import compute_batch_schedule

    sched = compute_batch_schedule(batch)
    if len(cleaned) > int(sched["on_farm_head"]):
        raise ValueError(
            f"Only {sched['on_farm_head']} head remaining on farm in {batch['name']}."
        )

    clean_retained_date = str(retained_date or "").strip()[:10] or local_today_iso()
    default_birth_year = (start_dt + timedelta(days=int(batch.get("days_to_birth") or 0))).year
    now_iso = datetime.utcnow().isoformat(timespec="seconds")

    with get_db_connection() as conn:
        if target_herd_id is None and str(new_herd_name or "").strip():
            sp = normalize_herd_species(new_herd_species or str(batch.get("species") or ""))
            ht = normalize_herd_type(new_herd_type, sp)
            hname = str(new_herd_name).strip()[:120]
            hcur = conn.execute(
                """
                INSERT INTO herds (user_id, name, species, herd_type, head_count, active, notes, created_at)
                VALUES (?, ?, ?, ?, 0, 1, '', ?)
                """,
                (uid, hname, sp, ht, now_iso),
            )
            hid = int(hcur.lastrowid)
        else:
            if not target_herd_id:
                raise ValueError("Select a destination herd or enter a new herd name.")
            h_row = conn.execute(
                "SELECT id, name FROM herds WHERE id = ? AND user_id = ?",
                (int(target_herd_id), uid),
            ).fetchone()
            if not h_row:
                raise ValueError("Destination herd not found.")
            hid = int(h_row["id"])
            hname = str(h_row["name"])

        dam_id = int(batch["dam_animal_id"]) if batch.get("dam_animal_id") else None
        if dam_id is not None:
            if not conn.execute(
                "SELECT id FROM herd_animals WHERE id = ? AND user_id = ?",
                (dam_id, uid),
            ).fetchone():
                dam_id = None
        sire_id = int(batch["sire_animal_id"]) if batch.get("sire_animal_id") else None
        if sire_id is not None:
            if not conn.execute(
                "SELECT id FROM herd_animals WHERE id = ? AND user_id = ?",
                (sire_id, uid),
            ).fetchone():
                sire_id = None

        created_ids: list[int] = []
        for entry in cleaned:
            raw_by = entry.get("birth_year")
            try:
                yr_val = int(raw_by) if raw_by not in (None, "") else default_birth_year
                if not (1900 <= yr_val <= 2200):
                    yr_val = default_birth_year
            except (TypeError, ValueError):
                yr_val = default_birth_year
            cur = conn.execute(
                """
                INSERT INTO herd_animals (
                    herd_id, user_id, name, sex_role, color, fiber_grade,
                    fleece_factors, birth_year, active, notes, created_at,
                    animal_purpose, dam_animal_id, sire_animal_id,
                    dam_external_name, sire_external_name,
                    source_batch_id, retained_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, '', '', ?, ?)
                """,
                (
                    hid,
                    uid,
                    str(entry["name"])[:80],
                    str(entry.get("sex_role") or "").strip()[:40],
                    str(entry.get("color") or "").strip()[:60],
                    normalize_fiber_grade(entry.get("fiber_grade")),
                    normalize_fleece_factors(entry.get("fleece_factors") or ""),
                    yr_val,
                    str(entry.get("notes") or "").strip(),
                    now_iso,
                    normalize_animal_purpose(entry.get("animal_purpose")),
                    dam_id,
                    sire_id,
                    bid,
                    clean_retained_date,
                ),
            )
            created_ids.append(int(cur.lastrowid))
        conn.commit()
    return {
        "herd_id": hid,
        "herd_name": hname,
        "animal_ids": created_ids,
        "count": len(created_ids),
    }


def undo_retained_batch_animal(
    user_id: int, batch_id: int, animal_id: int
) -> dict | None:
    """Undo retaining a batch animal; unlink instead of deleting if downstream records exist."""
    uid = int(user_id)
    bid = int(batch_id)
    aid = int(animal_id)
    with get_db_connection() as conn:
        row = conn.execute(
            """
            SELECT id, name FROM herd_animals
            WHERE id = ? AND user_id = ? AND source_batch_id = ?
            """,
            (aid, uid, bid),
        ).fetchone()
        if not row:
            return None
        name = str(row["name"] or "")
        has_shearings = conn.execute(
            "SELECT 1 FROM fiber_shearings WHERE animal_id = ? AND user_id = ? LIMIT 1",
            (aid, uid),
        ).fetchone()
        has_child_animals = conn.execute(
            """
            SELECT 1 FROM herd_animals
            WHERE user_id = ? AND (dam_animal_id = ? OR sire_animal_id = ?)
            LIMIT 1
            """,
            (uid, aid, aid),
        ).fetchone()
        has_child_batches = conn.execute(
            """
            SELECT 1 FROM batches
            WHERE user_id = ? AND (dam_animal_id = ? OR sire_animal_id = ?)
            LIMIT 1
            """,
            (uid, aid, aid),
        ).fetchone()
        if has_shearings or has_child_animals or has_child_batches:
            conn.execute(
                """
                UPDATE herd_animals
                SET source_batch_id = NULL, retained_date = ''
                WHERE id = ? AND user_id = ?
                """,
                (aid, uid),
            )
            conn.commit()
            return {"deleted": False, "name": name}
        conn.execute(
            "DELETE FROM herd_animals WHERE id = ? AND user_id = ?",
            (aid, uid),
        )
        conn.commit()
        return {"deleted": True, "name": name}


def toggle_herd_animal_active(user_id: int, animal_id: int, active: bool) -> bool:
    with get_db_connection() as conn:
        cur = conn.execute(
            "UPDATE herd_animals SET active = ? WHERE id = ? AND user_id = ?",
            (1 if active else 0, int(animal_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_herd_animal(user_id: int, animal_id: int) -> bool:
    uid = int(user_id)
    aid = int(animal_id)
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE batches SET dam_animal_id = NULL WHERE user_id = ? AND dam_animal_id = ?",
            (uid, aid),
        )
        conn.execute(
            "UPDATE batches SET sire_animal_id = NULL WHERE user_id = ? AND sire_animal_id = ?",
            (uid, aid),
        )
        conn.execute(
            "UPDATE herd_animals SET dam_animal_id = NULL WHERE user_id = ? AND dam_animal_id = ?",
            (uid, aid),
        )
        conn.execute(
            "UPDATE herd_animals SET sire_animal_id = NULL WHERE user_id = ? AND sire_animal_id = ?",
            (uid, aid),
        )
        conn.execute(
            "DELETE FROM animal_health_events WHERE user_id = ? AND animal_id = ?",
            (uid, aid),
        )
        conn.execute(
            "UPDATE animal_health_events SET sire_animal_id = NULL WHERE user_id = ? AND sire_animal_id = ?",
            (uid, aid),
        )
        cur = conn.execute(
            "DELETE FROM herd_animals WHERE id = ? AND user_id = ?",
            (aid, uid),
        )
        conn.commit()
        return cur.rowcount > 0


_DAM_ROLE_KEYWORDS = ("sow", "female", "dam", "doe", "ewe", "cow", "gilt", "hen", "mare", "mother")
_SIRE_ROLE_KEYWORDS = ("boar", "male", "sire", "buck", "ram", "bull", "rooster", "stallion", "father")
_NEUTRAL_ROLE_KEYWORDS = ("gelding", "barrow", "wether", "steer", "capon")


def classify_animal_role(sex_role: str | None) -> str:
    """Return 'dam', 'sire', or '' based on natural role text (checking 'female' before 'male')."""
    clean = str(sex_role or "").strip().lower()
    if not clean or any(kw in clean for kw in _NEUTRAL_ROLE_KEYWORDS):
        return ""
    if any(kw in clean for kw in _DAM_ROLE_KEYWORDS):
        return "dam"
    if any(kw in clean for kw in _SIRE_ROLE_KEYWORDS):
        return "sire"
    return ""


def get_lineage_picker_options(
    user_id: int,
) -> tuple[list[dict], dict[str, list[dict]]]:
    """Return (herds_list, animals_by_herd_id_str) for batch/litter lineage pickers."""
    uid = int(user_id)
    herds = list_herds(uid, include_inactive=True)
    herds_sorted = sorted(
        herds,
        key=lambda h: (
            0 if h.get("herd_type") == "breeding" else 1,
            0 if h.get("active") else 1,
            str(h.get("name") or "").lower(),
            int(h["id"]),
        ),
    )
    lineage_herds = [
        {
            "id": int(h["id"]),
            "name": str(h["name"]),
            "species": str(h.get("species") or ""),
            "species_label": str(h.get("species_label") or ""),
            "herd_type": str(h.get("herd_type") or "breeding"),
            "active": bool(h.get("active", 1)),
        }
        for h in herds_sorted
    ]
    animals = list_herd_animals(uid, include_inactive=True)
    by_herd: dict[str, list[dict]] = {}
    for a in animals:
        hid_key = str(int(a["herd_id"]))
        role_txt = str(a.get("sex_role") or "")
        by_herd.setdefault(hid_key, []).append(
            {
                "id": int(a["id"]),
                "herd_id": int(a["herd_id"]),
                "name": str(a["name"]),
                "sex_role": role_txt,
                "role_kind": classify_animal_role(role_txt),
                "active": bool(a.get("active", 1)),
            }
        )
    return lineage_herds, by_herd


def resolve_batch_lineage(
    user_id: int,
    source_herd_id: int | None,
    dam_animal_id: int | None,
    sire_animal_id: int | None,
    *,
    conn=None,
) -> tuple[int | None, int | None, int | None]:
    """Validate ownership & herd membership for (source_herd_id, dam_animal_id, sire_animal_id)."""
    uid = int(user_id)
    hid = int(source_herd_id) if source_herd_id else None
    dam = int(dam_animal_id) if dam_animal_id else None
    sire = int(sire_animal_id) if sire_animal_id else None

    if dam is not None and sire is not None and dam == sire:
        raise ValueError("Dam and Sire cannot be the same animal.")

    owns_conn = conn is None
    c = conn if conn is not None else get_db_connection()
    try:
        derived_herd: int | None = None
        for label, aid in (("Dam", dam), ("Sire", sire)):
            if aid is None:
                continue
            row = c.execute(
                "SELECT id, herd_id FROM herd_animals WHERE id = ? AND user_id = ?",
                (aid, uid),
            ).fetchone()
            if not row:
                raise ValueError(f"{label} breeder animal not found.")
            a_herd = int(row["herd_id"])
            if hid is not None and a_herd != hid:
                raise ValueError(f"{label} must belong to the selected Source Herd.")
            if derived_herd is not None and a_herd != derived_herd:
                raise ValueError("Dam and Sire must belong to the same herd.")
            derived_herd = a_herd

        if hid is None and derived_herd is not None:
            hid = derived_herd

        if hid is not None:
            h_row = c.execute(
                "SELECT id FROM herds WHERE id = ? AND user_id = ?",
                (hid, uid),
            ).fetchone()
            if not h_row:
                raise ValueError("Source Herd not found.")
        return hid, dam, sire
    finally:
        if owns_conn:
            c.close()


def update_batch_lineage(
    user_id: int,
    batch_id: int,
    source_herd_id: int | None,
    dam_animal_id: int | None = None,
    sire_animal_id: int | None = None,
) -> bool:
    """Attach or clear Source Herd, Dam, and Sire on an owned batch."""
    uid = int(user_id)
    bid = int(batch_id)
    with get_db_connection() as conn:
        hid, dam, sire = resolve_batch_lineage(
            uid, source_herd_id, dam_animal_id, sire_animal_id, conn=conn
        )
        cur = conn.execute(
            """
            UPDATE batches
            SET source_herd_id = ?, dam_animal_id = ?, sire_animal_id = ?
            WHERE id = ? AND user_id = ?
            """,
            (hid, dam, sire, bid, uid),
        )
        conn.commit()
        return cur.rowcount > 0


def get_batch_lineage_display(user_id: int, batch: dict) -> dict | None:
    """Resolve display metadata for a batch's linked herd, dam, and sire."""
    hid = batch.get("source_herd_id")
    dam_id = batch.get("dam_animal_id")
    sire_id = batch.get("sire_animal_id")
    if not (hid or dam_id or sire_id):
        return None
    uid = int(user_id)
    with get_db_connection() as conn:
        herd_row = (
            conn.execute(
                "SELECT id, name, species FROM herds WHERE id = ? AND user_id = ?",
                (int(hid), uid),
            ).fetchone()
            if hid
            else None
        )
        dam_row = (
            conn.execute(
                "SELECT id, herd_id, name, sex_role, active FROM herd_animals WHERE id = ? AND user_id = ?",
                (int(dam_id), uid),
            ).fetchone()
            if dam_id
            else None
        )
        sire_row = (
            conn.execute(
                "SELECT id, herd_id, name, sex_role, active FROM herd_animals WHERE id = ? AND user_id = ?",
                (int(sire_id), uid),
            ).fetchone()
            if sire_id
            else None
        )
    if not (herd_row or dam_row or sire_row):
        return None
    eff_herd_id = (
        int(herd_row["id"])
        if herd_row
        else int((dam_row or sire_row)["herd_id"])
    )
    return {
        "herd_id": eff_herd_id,
        "herd_name": str(herd_row["name"]) if herd_row else f"Herd #{eff_herd_id}",
        "dam_id": int(dam_row["id"]) if dam_row else None,
        "dam_name": str(dam_row["name"]) if dam_row else "",
        "dam_role": str(dam_row["sex_role"] or "") if dam_row else "",
        "sire_id": int(sire_row["id"]) if sire_row else None,
        "sire_name": str(sire_row["name"]) if sire_row else "",
        "sire_role": str(sire_row["sex_role"] or "") if sire_row else "",
    }


def add_herd_feed_log(
    user_id: int,
    herd_id: int,
    feed_date: str,
    feed_category: str = "grain",
    quantity: float = 0.0,
    unit: str = "bags",
    weight_lbs: float = 0.0,
    cost_total: float = 0.0,
    vendor: str = "",
    notes: str = "",
    receipt_url: str = "",
    drive_file_id: str = "",
    receipt_group_id: str = "",
    delivery_fee: float = 0.0,
) -> int:
    clean_date = (feed_date or local_today_iso()).strip()[:10]
    fcat = normalize_herd_feed_category(feed_category)
    funit = normalize_herd_feed_unit(unit, fcat)
    now_iso = datetime.utcnow().isoformat(timespec="seconds")

    with get_db_connection() as conn:
        owned = conn.execute(
            "SELECT id FROM herds WHERE id = ? AND user_id = ?",
            (int(herd_id), int(user_id)),
        ).fetchone()
        if not owned:
            raise ValueError("Herd not found.")
        cur = conn.execute(
            """
            INSERT INTO herd_feed_logs (
                user_id, herd_id, feed_date, feed_category, quantity, unit,
                weight_lbs, cost_total, delivery_fee, vendor, notes, receipt_url,
                drive_file_id, receipt_group_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(user_id),
                int(herd_id),
                clean_date,
                fcat,
                round(float(quantity or 0.0), 2),
                funit,
                round(float(weight_lbs or 0.0), 1),
                round(float(cost_total or 0.0), 2),
                round(float(delivery_fee or 0.0), 2),
                str(vendor or "").strip(),
                str(notes or "").strip(),
                str(receipt_url or "").strip(),
                str(drive_file_id or "").strip(),
                str(receipt_group_id or "").strip(),
                now_iso,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def list_herd_feed_logs(
    user_id: int, herd_id: int | None = None, limit: int = 500
) -> list[dict]:
    params: list = [int(user_id)]
    herd_clause = ""
    if herd_id is not None:
        herd_clause = " AND fl.herd_id = ?"
        params.append(int(herd_id))
    params.append(int(limit))
    with get_db_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT fl.*, h.name AS herd_name, h.species AS herd_species, h.herd_type
            FROM herd_feed_logs fl
            JOIN herds h ON h.id = fl.herd_id
            WHERE fl.user_id = ?{herd_clause}
            ORDER BY fl.feed_date DESC, fl.id DESC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
        return [dict(r) for r in rows]


def attach_herd_feed_receipt(
    log_id: int,
    user_id: int,
    receipt_url: str,
    drive_file_id: str = "",
) -> bool:
    clean_url = str(receipt_url or "").strip()
    if not clean_url:
        return False
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            UPDATE herd_feed_logs
            SET receipt_url = ?,
                drive_file_id = COALESCE(NULLIF(?, ''), drive_file_id)
            WHERE id = ? AND user_id = ?
            """,
            (clean_url, str(drive_file_id or "").strip(), int(log_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_herd_feed_log(user_id: int, log_id: int) -> bool:
    with get_db_connection() as conn:
        cur = conn.execute(
            "DELETE FROM herd_feed_logs WHERE id = ? AND user_id = ?",
            (int(log_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0
