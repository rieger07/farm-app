"""Pure pedigree tree, offspring lookup, common-ancestor COI check, and genetics scorecard."""

from __future__ import annotations

from collections import Counter

from homestead.db.fiber import (
    fiber_grade_label,
    fleece_factor_labels,
    get_alpaca_color_code,
    normalize_fiber_grade,
    parse_fleece_factors,
)

# Exact keys match ALPACA_FIBER_GRADES in homestead/db/fiber.py (0 = finest, 6 = coarsest).
GRADE_RANK: dict[str, int] = {
    "grade_0": 0,
    "grade_1": 1,
    "grade_2": 2,
    "grade_3": 3,
    "grade_4": 4,
    "grade_5": 5,
    "grade_6": 6,
}

_ANIMAL_PURPOSE_LABELS: dict[str, str] = {
    "breeding": "Breeding",
    "fiber": "Fiber",
    "meat": "Meat / Market",
    "pet": "Pet / Companion",
    "show": "Show",
    "guard": "Guardian",
    "working": "Working",
    "other": "Other",
}


def _to_int(val: object) -> int | None:
    if val is None or val == "":
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        return None
    return iv if iv > 0 else None


def _purpose_label(raw: str | None) -> str:
    clean = str(raw or "").strip()
    if not clean:
        return ""
    return _ANIMAL_PURPOSE_LABELS.get(clean.lower(), clean.replace("_", " ").title())


def _grade_rank(raw: str | None) -> int | None:
    norm = normalize_fiber_grade(raw)
    return GRADE_RANK.get(norm) if norm else None


def _animal_factor_keys(anm: dict) -> list[str]:
    raw = anm.get("fleece_factor_list")
    if not raw:
        raw = anm.get("fleece_factors")
    return parse_fleece_factors(raw)


def _animal_factor_labels(anm: dict) -> list[str]:
    keys = _animal_factor_keys(anm)
    if keys:
        return fleece_factor_labels(keys)
    existing = anm.get("fleece_factor_labels")
    return list(existing) if isinstance(existing, (list, tuple)) else []


def _shearing_sort_key(sh: dict) -> tuple[str, int]:
    return (str(sh.get("shear_date") or ""), int(sh.get("id") or 0))


def _extract_batch(sched: dict) -> dict:
    inner = sched.get("batch")
    return inner if isinstance(inner, dict) else sched


def _unknown_node(role_label: str) -> dict:
    return {
        "kind": "unknown",
        "id": None,
        "name": "Unknown",
        "herd_id": None,
        "herd_name": "",
        "sex_role": "",
        "animal_purpose": "",
        "animal_purpose_label": "",
        "color": "",
        "color_code": "",
        "fiber_grade": "",
        "fiber_grade_label": "",
        "fleece_factor_labels": [],
        "birth_year": None,
        "source_batch_id": None,
        "source_batch_name": "",
        "active": False,
        "role_label": role_label,
        "dam": None,
        "sire": None,
    }


def _external_node(name: str, role_label: str) -> dict:
    node = _unknown_node(role_label)
    node["kind"] = "external"
    node["name"] = str(name or "").strip()
    return node


def _known_node(anm: dict, herds_by_id: dict[int, dict], role_label: str) -> dict:
    hid = _to_int(anm.get("herd_id"))
    herd = herds_by_id.get(hid, {}) if hid is not None else {}
    herd_name = str(anm.get("herd_name") or herd.get("name") or "")
    color = str(anm.get("color") or "").strip()
    color_code = str(anm.get("color_code") or get_alpaca_color_code(color))
    grade = normalize_fiber_grade(anm.get("fiber_grade"))
    grade_lbl = str(anm.get("fiber_grade_label") or fiber_grade_label(grade))
    purpose = str(anm.get("animal_purpose") or "").strip()
    birth_raw = anm.get("birth_year")
    birth_year = int(birth_raw) if birth_raw not in (None, "", 0) else None
    src_bid = _to_int(anm.get("source_batch_id"))
    return {
        "kind": "known",
        "id": int(anm["id"]),
        "name": str(anm.get("name") or f"Animal #{anm['id']}"),
        "herd_id": hid,
        "herd_name": herd_name,
        "sex_role": str(anm.get("sex_role") or ""),
        "animal_purpose": purpose,
        "animal_purpose_label": _purpose_label(purpose),
        "color": color,
        "color_code": color_code,
        "fiber_grade": grade,
        "fiber_grade_label": grade_lbl,
        "fleece_factor_labels": _animal_factor_labels(anm),
        "birth_year": birth_year,
        "source_batch_id": src_bid,
        "source_batch_name": str(anm.get("source_batch_name") or ""),
        "active": bool(anm.get("active", 1)),
        "role_label": role_label,
        "dam": None,
        "sire": None,
    }


def _clone_node_for_column(node: dict) -> dict:
    """Return a shallow node copy without child links to keep generations JSON-safe."""
    return {k: v for k, v in node.items() if k not in ("dam", "sire", "generations")}


def build_pedigree_tree(
    animals: list[dict],
    animal_id: int,
    *,
    herds_by_id: dict[int, dict] | None = None,
    max_depth: int = 3,
) -> dict | None:
    """Build a recursive ancestor tree and flattened generation columns up to max_depth."""
    target_id = _to_int(animal_id)
    if target_id is None:
        return None

    animals_by_id = {int(a["id"]): a for a in animals if a.get("id") is not None}
    subject = animals_by_id.get(target_id)
    if subject is None:
        return None

    h_map = herds_by_id or {}
    depth_limit = max(0, int(max_depth))

    def _build_node(
        anm: dict | None,
        *,
        external_name: str,
        role_label: str,
        depth: int,
        visited: frozenset[int],
    ) -> dict:
        if anm is not None:
            aid = int(anm["id"])
            node = _known_node(anm, h_map, role_label)
            if depth < depth_limit:
                next_visited = visited | {aid}
                dam_id = _to_int(anm.get("dam_animal_id"))
                sire_id = _to_int(anm.get("sire_animal_id"))
                dam_ext = str(anm.get("dam_external_name") or "").strip()
                sire_ext = str(anm.get("sire_external_name") or "").strip()

                dam_anm = (
                    animals_by_id.get(dam_id)
                    if (dam_id is not None and dam_id not in next_visited)
                    else None
                )
                sire_anm = (
                    animals_by_id.get(sire_id)
                    if (sire_id is not None and sire_id not in next_visited)
                    else None
                )

                node["dam"] = _build_node(
                    dam_anm,
                    external_name=dam_ext if dam_anm is None else "",
                    role_label="Dam",
                    depth=depth + 1,
                    visited=next_visited,
                )
                node["sire"] = _build_node(
                    sire_anm,
                    external_name=sire_ext if sire_anm is None else "",
                    role_label="Sire",
                    depth=depth + 1,
                    visited=next_visited,
                )
            return node

        node = _external_node(external_name, role_label) if external_name else _unknown_node(role_label)
        if depth < depth_limit:
            node["dam"] = _build_node(
                None,
                external_name="",
                role_label="Dam",
                depth=depth + 1,
                visited=visited,
            )
            node["sire"] = _build_node(
                None,
                external_name="",
                role_label="Sire",
                depth=depth + 1,
                visited=visited,
            )
        return node

    root = _build_node(
        subject,
        external_name="",
        role_label="",
        depth=0,
        visited=frozenset(),
    )

    generations: list[list[dict]] = []
    frontier: list[dict] = [root]
    for _ in range(depth_limit + 1):
        generations.append([_clone_node_for_column(n) for n in frontier])
        next_frontier: list[dict] = []
        for n in frontier:
            if n.get("dam") is not None:
                next_frontier.append(n["dam"])
            if n.get("sire") is not None:
                next_frontier.append(n["sire"])
        if not next_frontier:
            break
        frontier = next_frontier

    root["generations"] = generations
    return root


def list_animal_offspring(
    animals: list[dict],
    schedules: list[dict],
    animal_id: int,
    *,
    herds_by_id: dict[int, dict] | None = None,
) -> dict:
    """List named offspring animals and grow-out batches sired or dammed by animal_id."""
    target_id = _to_int(animal_id)
    if target_id is None:
        return {"named_offspring": [], "batches": []}

    h_map = herds_by_id or {}
    animals_by_id = {int(a["id"]): a for a in animals if a.get("id") is not None}

    batch_names_by_id: dict[int, str] = {}
    retained_by_batch: dict[int, int] = {}
    for s in schedules:
        b = _extract_batch(s)
        bid = _to_int(b.get("id"))
        if bid is not None:
            batch_names_by_id[bid] = str(b.get("name") or "")

    for a in animals:
        src_bid = _to_int(a.get("source_batch_id"))
        if src_bid is not None:
            retained_by_batch[src_bid] = retained_by_batch.get(src_bid, 0) + 1

    named_offspring: list[dict] = []
    for a in animals:
        dam_id = _to_int(a.get("dam_animal_id"))
        sire_id = _to_int(a.get("sire_animal_id"))
        if dam_id != target_id and sire_id != target_id:
            continue

        if dam_id == target_id:
            role = "Dam"
            other_id = sire_id
            other_ext = str(a.get("sire_external_name") or "").strip()
        else:
            role = "Sire"
            other_id = dam_id
            other_ext = str(a.get("dam_external_name") or "").strip()

        other_anm = animals_by_id.get(other_id) if other_id is not None else None
        other_name = (
            str(other_anm.get("name") or f"Animal #{other_id}")
            if other_anm is not None
            else other_ext
        )

        hid = _to_int(a.get("herd_id"))
        herd = h_map.get(hid, {}) if hid is not None else {}
        herd_name = str(a.get("herd_name") or herd.get("name") or "")
        color = str(a.get("color") or "").strip()
        grade = normalize_fiber_grade(a.get("fiber_grade"))
        purpose = str(a.get("animal_purpose") or "").strip()
        birth_raw = a.get("birth_year")
        birth_year = int(birth_raw) if birth_raw not in (None, "", 0) else None
        src_bid = _to_int(a.get("source_batch_id"))
        src_bname = str(a.get("source_batch_name") or (batch_names_by_id.get(src_bid, "") if src_bid else ""))

        named_offspring.append(
            {
                "id": int(a["id"]),
                "name": str(a.get("name") or f"Animal #{a['id']}"),
                "herd_id": hid,
                "herd_name": herd_name,
                "sex_role": str(a.get("sex_role") or ""),
                "role": role,
                "other_parent_id": other_id,
                "other_parent_name": other_name,
                "color": color,
                "color_code": str(a.get("color_code") or get_alpaca_color_code(color)),
                "fiber_grade": grade,
                "fiber_grade_label": str(a.get("fiber_grade_label") or fiber_grade_label(grade)),
                "fleece_factor_labels": _animal_factor_labels(a),
                "animal_purpose": purpose,
                "animal_purpose_label": _purpose_label(purpose),
                "birth_year": birth_year,
                "active": bool(a.get("active", 1)),
                "source_batch_id": src_bid,
                "source_batch_name": src_bname,
            }
        )
    named_offspring.sort(key=lambda r: (-(r["birth_year"] or 0), r["name"].lower()))

    batches: list[dict] = []
    for s in schedules:
        b = _extract_batch(s)
        dam_id = _to_int(b.get("dam_animal_id"))
        sire_id = _to_int(b.get("sire_animal_id"))
        if dam_id != target_id and sire_id != target_id:
            continue
        bid = _to_int(b.get("id"))
        role = "Dam" if dam_id == target_id else "Sire"
        explicit_ret = int(s.get("retained_head") or b.get("retained_head") or 0)
        promoted_ret = retained_by_batch.get(bid, 0) if bid is not None else 0
        retained_head = max(explicit_ret, promoted_ret)
        if "active" in s:
            is_active = bool(s["active"])
        else:
            is_active = not bool(s.get("is_fully_harvested"))

        batches.append(
            {
                "id": bid,
                "name": str(b.get("name") or ""),
                "start_date": str(b.get("start_date") or ""),
                "role": role,
                "initial_quantity": int(s.get("initial_quantity") or 0),
                "surviving_quantity": int(s.get("surviving_quantity") or 0),
                "survival_pct": s.get("survival_pct"),
                "harvested_head": int(s.get("harvested_head") or 0),
                "actual_avg_yield_per_head": float(s.get("actual_avg_yield_per_head") or 0.0),
                "actual_fcr": s.get("actual_fcr"),
                "retained_head": retained_head,
                "historic_incomplete": bool(b.get("historic_incomplete") or s.get("historic_incomplete")),
                "active": is_active,
            }
        )
    batches.sort(key=lambda r: (r["start_date"], r["id"] or 0), reverse=True)

    return {"named_offspring": named_offspring, "batches": batches}


def _enumerate_ancestor_paths(
    animals_by_id: dict[int, dict],
    start_id: int,
    max_depth: int,
) -> list[tuple[int, ...]]:
    paths: list[tuple[int, ...]] = []
    seen: set[tuple[int, ...]] = set()
    stack: list[tuple[int, ...]] = [(start_id,)]
    max_len = max(0, int(max_depth)) + 1

    while stack:
        path = stack.pop()
        if path not in seen:
            seen.add(path)
            paths.append(path)
        if len(path) >= max_len:
            continue
        anm = animals_by_id.get(path[-1])
        if anm is None:
            continue
        for parent_key in ("dam_animal_id", "sire_animal_id"):
            pid = _to_int(anm.get(parent_key))
            if pid is None or pid in path or pid not in animals_by_id:
                continue
            stack.append(path + (pid,))
    return paths


def _classify_relationship(step_pairs: list[tuple[int, int]], max_depth: int) -> str:
    if not step_pairs:
        return f"Unrelated (within {max_depth} generations)"
    norm_counts = Counter(tuple(sorted(pair)) for pair in step_pairs)
    if norm_counts.get((0, 1), 0) >= 1:
        return "Parent × Offspring"
    if norm_counts.get((1, 1), 0) >= 2:
        return "Full Siblings"
    if norm_counts.get((1, 1), 0) == 1:
        return "Half Siblings"
    if norm_counts.get((0, 2), 0) >= 1:
        return "Grandparent × Grandchild"
    if norm_counts.get((1, 2), 0) >= 2:
        return "Aunt/Uncle × Niece/Nephew"
    if norm_counts.get((2, 2), 0) >= 2:
        return "First Cousins"
    return "Linebred (Shared Ancestor)"


def _build_fiber_notes(dam: dict, sire: dict) -> list[str]:
    notes: list[str] = []
    dam_factors = set(_animal_factor_keys(dam))
    sire_factors = set(_animal_factor_keys(sire))
    dam_name = str(dam.get("name") or "Dam")
    sire_name = str(sire.get("name") or "Sire")

    if ("suri" in dam_factors) != ("suri" in sire_factors):
        suri_parent = dam_name if "suri" in dam_factors else sire_name
        other_parent = sire_name if "suri" in dam_factors else dam_name
        notes.append(
            f"Fleece type mismatch: {suri_parent} is Suri while {other_parent} is Huacaya/non-Suri. "
            "Keep fleece types separated when pairing or milling."
        )

    if "high_guard_hair" in dam_factors or "high_guard_hair" in sire_factors:
        flagged = [
            n
            for n, fs in ((dam_name, dam_factors), (sire_name, sire_factors))
            if "high_guard_hair" in fs
        ]
        notes.append(
            f"High guard hair flagged on {' and '.join(flagged)}; monitor offspring fleece softness."
        )

    d_grade = normalize_fiber_grade(dam.get("fiber_grade"))
    s_grade = normalize_fiber_grade(sire.get("fiber_grade"))
    d_rank = GRADE_RANK.get(d_grade) if d_grade else None
    s_rank = GRADE_RANK.get(s_grade) if s_grade else None
    if d_rank is not None and s_rank is not None:
        d_lbl = fiber_grade_label(d_grade)
        s_lbl = fiber_grade_label(s_grade)
        if d_rank == s_rank:
            notes.append(f"Matched fiber grade: both parents are {d_lbl}.")
        else:
            finer_name = dam_name if d_rank < s_rank else sire_name
            avg_rank = round((d_rank + s_rank) / 2.0, 1)
            notes.append(
                f"Fiber grade pairing: {dam_name} ({d_lbl}) × {sire_name} ({s_lbl}). "
                f"{finer_name} is finer; midpoint grade index is {avg_rank:.1f}."
            )
    elif d_grade or s_grade:
        graded_name = dam_name if d_grade else sire_name
        graded_lbl = fiber_grade_label(d_grade or s_grade)
        ungraded_name = sire_name if d_grade else dam_name
        notes.append(
            f"Fiber grade: {graded_name} is {graded_lbl}; {ungraded_name} is not graded yet."
        )

    d_color = str(dam.get("color") or "").strip()
    s_color = str(sire.get("color") or "").strip()
    if d_color and s_color:
        d_code = get_alpaca_color_code(d_color)
        s_code = get_alpaca_color_code(s_color)
        d_disp = f"{d_color} ({d_code})" if d_code else d_color
        s_disp = f"{s_color} ({s_code})" if s_code else s_color
        if d_color.lower() == s_color.lower():
            notes.append(f"Matched color pairing: both parents are {d_disp}.")
        else:
            notes.append(f"Color pairing: {d_disp} × {s_disp}.")

    return notes


def check_common_ancestors(
    animals: list[dict],
    dam_id: int | None,
    sire_id: int | None,
    *,
    max_depth: int = 5,
) -> dict:
    """Compute shared ancestors and Wright's inbreeding coefficient (F_A ignored)."""
    d_id = _to_int(dam_id)
    s_id = _to_int(sire_id)
    animals_by_id = {int(a["id"]): a for a in animals if a.get("id") is not None}

    dam = animals_by_id.get(d_id) if d_id is not None else None
    sire = animals_by_id.get(s_id) if s_id is not None else None
    dam_name = str(dam.get("name") or "") if dam is not None else ""
    sire_name = str(sire.get("name") or "") if sire is not None else ""

    if d_id is None or s_id is None:
        return {
            "valid": False,
            "error": "Select both a Dam and a Sire to check lineage.",
            "dam_id": d_id,
            "sire_id": s_id,
            "dam_name": dam_name,
            "sire_name": sire_name,
            "coi_pct": 0.0,
            "risk": "clear",
            "relationship": "",
            "common_ancestors": [],
            "fiber_notes": [],
        }

    if d_id == s_id:
        return {
            "valid": False,
            "error": "Dam and Sire cannot be the same animal.",
            "dam_id": d_id,
            "sire_id": s_id,
            "dam_name": dam_name,
            "sire_name": sire_name,
            "coi_pct": 0.0,
            "risk": "high",
            "relationship": "",
            "common_ancestors": [],
            "fiber_notes": [],
        }

    if dam is None or sire is None:
        return {
            "valid": False,
            "error": "Selected parent animal was not found.",
            "dam_id": d_id,
            "sire_id": s_id,
            "dam_name": dam_name,
            "sire_name": sire_name,
            "coi_pct": 0.0,
            "risk": "clear",
            "relationship": "",
            "common_ancestors": [],
            "fiber_notes": [],
        }

    depth_limit = max(1, int(max_depth))
    dam_paths = _enumerate_ancestor_paths(animals_by_id, d_id, depth_limit)
    sire_paths = _enumerate_ancestor_paths(animals_by_id, s_id, depth_limit)

    dam_by_end: dict[int, list[tuple[int, ...]]] = {}
    for p in dam_paths:
        dam_by_end.setdefault(p[-1], []).append(p)
    sire_by_end: dict[int, list[tuple[int, ...]]] = {}
    for p in sire_paths:
        sire_by_end.setdefault(p[-1], []).append(p)

    shared_ids = set(dam_by_end) & set(sire_by_end)
    total_coi = 0.0
    ancestor_acc: dict[int, dict] = {}
    step_pairs: list[tuple[int, int]] = []

    for cid in shared_ids:
        for pd in dam_by_end[cid]:
            pd_prefix = set(pd[:-1])
            for ps in sire_by_end[cid]:
                if not pd_prefix.isdisjoint(ps[:-1]):
                    continue
                d_steps = len(pd) - 1
                s_steps = len(ps) - 1
                contrib = 0.5 ** (d_steps + s_steps + 1)
                total_coi += contrib
                step_pairs.append((d_steps, s_steps))

                acc = ancestor_acc.get(cid)
                if acc is None:
                    anc = animals_by_id[cid]
                    ancestor_acc[cid] = {
                        "id": cid,
                        "name": str(anc.get("name") or f"Animal #{cid}"),
                        "herd_id": _to_int(anc.get("herd_id")),
                        "best_key": (d_steps + s_steps, d_steps, s_steps),
                        "dam_steps": d_steps,
                        "sire_steps": s_steps,
                        "dam_path_names": [
                            str(animals_by_id[nid].get("name") or f"Animal #{nid}") for nid in pd
                        ],
                        "sire_path_names": [
                            str(animals_by_id[nid].get("name") or f"Animal #{nid}") for nid in ps
                        ],
                        "contribution": contrib,
                    }
                else:
                    acc["contribution"] += contrib
                    cand_key = (d_steps + s_steps, d_steps, s_steps)
                    if cand_key < acc["best_key"]:
                        acc["best_key"] = cand_key
                        acc["dam_steps"] = d_steps
                        acc["sire_steps"] = s_steps
                        acc["dam_path_names"] = [
                            str(animals_by_id[nid].get("name") or f"Animal #{nid}") for nid in pd
                        ]
                        acc["sire_path_names"] = [
                            str(animals_by_id[nid].get("name") or f"Animal #{nid}") for nid in ps
                        ]

    coi_pct = round(min(1.0, total_coi) * 100.0, 2)
    if coi_pct >= 12.5:
        risk = "high"
    elif coi_pct > 0:
        risk = "moderate"
    else:
        risk = "clear"

    common_ancestors = [
        {
            "id": a["id"],
            "name": a["name"],
            "herd_id": a["herd_id"],
            "dam_steps": a["dam_steps"],
            "sire_steps": a["sire_steps"],
            "dam_path_names": a["dam_path_names"],
            "sire_path_names": a["sire_path_names"],
            "contribution_pct": round(a["contribution"] * 100.0, 2),
        }
        for a in ancestor_acc.values()
    ]
    common_ancestors.sort(
        key=lambda r: (min(r["dam_steps"], r["sire_steps"]), r["dam_steps"] + r["sire_steps"], r["name"].lower())
    )

    return {
        "valid": True,
        "error": "",
        "dam_id": d_id,
        "sire_id": s_id,
        "dam_name": dam_name,
        "sire_name": sire_name,
        "coi_pct": coi_pct,
        "risk": risk,
        "relationship": _classify_relationship(step_pairs, depth_limit),
        "common_ancestors": common_ancestors,
        "fiber_notes": _build_fiber_notes(dam, sire),
    }


def _avg_or_none(values: list[float], digits: int = 2) -> float | None:
    return round(sum(values) / len(values), digits) if values else None


def compute_genetics_scorecard(
    animals: list[dict],
    herds: list[dict],
    schedules: list[dict],
    shearings: list[dict],
) -> dict:
    """Compute per-animal bloodline metrics and per-(dam, sire) pairing performance."""
    herds_by_id = {int(h["id"]): h for h in herds if h.get("id") is not None}
    animals_by_id = {int(a["id"]): a for a in animals if a.get("id") is not None}

    shearings_by_animal: dict[int, list[dict]] = {}
    for sh in shearings:
        aid = _to_int(sh.get("animal_id"))
        if aid is not None:
            shearings_by_animal.setdefault(aid, []).append(sh)
    for aid in shearings_by_animal:
        shearings_by_animal[aid].sort(key=_shearing_sort_key)

    named_offspring_by_parent: dict[int, list[dict]] = {}
    promoted_by_batch: dict[int, set[int]] = {}
    pair_acc: dict[tuple[int, int], dict] = {}

    def _get_pair(did: int, sid: int) -> dict:
        key = (did, sid)
        acc = pair_acc.get(key)
        if acc is None:
            acc = {
                "dam_id": did,
                "sire_id": sid,
                "litters_count": 0,
                "named_offspring_ids": set(),
                "offspring_started": 0,
                "offspring_surviving": 0,
                "complete_init": 0,
                "complete_surv": 0,
                "harv_head_total": 0,
                "dressed_lbs_total": 0.0,
                "fcr_values": [],
                "revenue_total": 0.0,
            }
            pair_acc[key] = acc
        return acc

    for anm in animals:
        aid = _to_int(anm.get("id"))
        if aid is None:
            continue
        did = _to_int(anm.get("dam_animal_id"))
        sid = _to_int(anm.get("sire_animal_id"))
        if did is not None:
            named_offspring_by_parent.setdefault(did, []).append(anm)
        if sid is not None and sid != did:
            named_offspring_by_parent.setdefault(sid, []).append(anm)
        if did is not None and sid is not None:
            _get_pair(did, sid)["named_offspring_ids"].add(aid)
        src_bid = _to_int(anm.get("source_batch_id"))
        if src_bid is not None:
            promoted_by_batch.setdefault(src_bid, set()).add(aid)

    batches_by_parent: dict[int, list[dict]] = {}
    for s in schedules:
        b = _extract_batch(s)
        did = _to_int(b.get("dam_animal_id"))
        sid = _to_int(b.get("sire_animal_id"))
        if did is not None and did in animals_by_id:
            batches_by_parent.setdefault(did, []).append(s)
        if sid is not None and sid in animals_by_id and sid != did:
            batches_by_parent.setdefault(sid, []).append(s)
        if did is not None and sid is not None:
            p = _get_pair(did, sid)
            init_q = int(s.get("initial_quantity") or 0)
            surv_q = int(s.get("surviving_quantity") or 0)
            harv_hd = int(s.get("harvested_head") or 0)
            dressed = float(s.get("actual_dressed_lbs") or 0.0)
            is_inc = bool(b.get("historic_incomplete") or s.get("historic_incomplete"))
            p["litters_count"] += 1
            p["offspring_started"] += init_q
            p["offspring_surviving"] += surv_q
            p["revenue_total"] += float(s.get("actual_sales_revenue") or 0.0)
            if not is_inc:
                p["complete_init"] += init_q
                p["complete_surv"] += surv_q
                if harv_hd > 0 and dressed > 0:
                    p["harv_head_total"] += harv_hd
                    p["dressed_lbs_total"] += dressed
                fcr_val = s.get("actual_fcr")
                if fcr_val is not None and float(fcr_val) > 0 and harv_hd > 0:
                    p["fcr_values"].append(float(fcr_val))

    def _animal_own_grade(anm: dict, sh_list: list[dict]) -> str:
        for sh in reversed(sh_list):
            g = normalize_fiber_grade(sh.get("fiber_grade"))
            if g:
                return g
        return normalize_fiber_grade(anm.get("fiber_grade"))

    bloodlines: list[dict] = []
    for aid, anm in animals_by_id.items():
        parent_scheds = batches_by_parent.get(aid, [])
        named_offspring = named_offspring_by_parent.get(aid, [])
        own_shearings = shearings_by_animal.get(aid, [])
        if not parent_scheds and not named_offspring and not own_shearings:
            continue

        roles_set: set[str] = set()
        litters_count = len(parent_scheds)
        offspring_started = 0
        offspring_surviving = 0
        complete_init = 0
        complete_surv = 0
        harv_head_total = 0
        dressed_lbs_total = 0.0
        fcr_values: list[float] = []
        cost_values: list[float] = []
        revenue_total = 0.0
        retained_ids: set[int] = {int(o["id"]) for o in named_offspring if o.get("id") is not None}

        for s in parent_scheds:
            b = _extract_batch(s)
            if _to_int(b.get("dam_animal_id")) == aid:
                roles_set.add("Dam")
            if _to_int(b.get("sire_animal_id")) == aid:
                roles_set.add("Sire")
            bid = _to_int(b.get("id"))
            if bid is not None and bid in promoted_by_batch:
                retained_ids.update(promoted_by_batch[bid])

            init_q = int(s.get("initial_quantity") or 0)
            surv_q = int(s.get("surviving_quantity") or 0)
            harv_hd = int(s.get("harvested_head") or 0)
            dressed = float(s.get("actual_dressed_lbs") or 0.0)
            is_inc = bool(b.get("historic_incomplete") or s.get("historic_incomplete"))

            offspring_started += init_q
            offspring_surviving += surv_q
            revenue_total += float(s.get("actual_sales_revenue") or 0.0)
            if not is_inc:
                complete_init += init_q
                complete_surv += surv_q
                if harv_hd > 0 and dressed > 0:
                    harv_head_total += harv_hd
                    dressed_lbs_total += dressed
                fcr_val = s.get("actual_fcr")
                if fcr_val is not None and float(fcr_val) > 0 and harv_hd > 0:
                    fcr_values.append(float(fcr_val))
                cpl_raw = (
                    s.get("reconciled_cost_per_lb_meat")
                    if s.get("reconciled_cost_per_lb_meat") is not None
                    else s.get("actual_cost_per_lb")
                )
                if cpl_raw is not None and float(cpl_raw) > 0 and harv_hd > 0:
                    cost_values.append(float(cpl_raw))

        for off in named_offspring:
            if _to_int(off.get("dam_animal_id")) == aid:
                roles_set.add("Dam")
            if _to_int(off.get("sire_animal_id")) == aid:
                roles_set.add("Sire")

        roles_sorted = sorted(roles_set)
        primary_role = "Dam" if "Dam" in roles_set else ("Sire" if "Sire" in roles_set else "")

        own_clip_count = len(own_shearings)
        own_total_lbs = sum(float(sh.get("total_lbs") or 0.0) for sh in own_shearings)
        own_prime_lbs = sum(float(sh.get("prime_lbs") or 0.0) for sh in own_shearings)
        own_avg_clip = round(own_total_lbs / own_clip_count, 2) if own_clip_count > 0 else None
        own_prime_pct = round((own_prime_lbs / own_total_lbs) * 100.0, 1) if own_total_lbs > 0 else None
        own_grade = _animal_own_grade(anm, own_shearings)

        offspring_clip_vals: list[float] = []
        offspring_grade_counts: Counter[str] = Counter()
        inherited_factor_keys: set[str] = set()
        for off in named_offspring:
            oid = _to_int(off.get("id"))
            off_sh = shearings_by_animal.get(oid, []) if oid is not None else []
            for sh in off_sh:
                offspring_clip_vals.append(float(sh.get("total_lbs") or 0.0))
            off_grade = _animal_own_grade(off, off_sh)
            if off_grade:
                offspring_grade_counts[off_grade] += 1
            inherited_factor_keys.update(_animal_factor_keys(off))

        offspring_avg_clip = _avg_or_none(offspring_clip_vals, 2)
        clip_delta = (
            round(offspring_avg_clip - own_avg_clip, 2)
            if (offspring_avg_clip is not None and own_avg_clip is not None)
            else None
        )
        if offspring_grade_counts:
            sorted_grades = sorted(
                offspring_grade_counts.items(),
                key=lambda item: (GRADE_RANK.get(item[0], 99), item[0]),
            )
            offspring_grades_summary = ", ".join(
                f"{cnt}× {fiber_grade_label(g)}" for g, cnt in sorted_grades
            )
        else:
            offspring_grades_summary = ""

        hid = _to_int(anm.get("herd_id"))
        herd = herds_by_id.get(hid, {}) if hid is not None else {}
        color = str(anm.get("color") or "").strip()

        bloodlines.append(
            {
                "animal_id": aid,
                "name": str(anm.get("name") or f"Animal #{aid}"),
                "herd_id": hid,
                "herd_name": str(anm.get("herd_name") or herd.get("name") or ""),
                "herd_species": str(herd.get("species") or ""),
                "herd_type": str(herd.get("herd_type") or ""),
                "sex_role": str(anm.get("sex_role") or ""),
                "roles": roles_sorted,
                "role_label": str(anm.get("sex_role") or " / ".join(roles_sorted)),
                "primary_role": primary_role,
                "active": bool(anm.get("active", 1)),
                "color": color,
                "color_code": str(anm.get("color_code") or get_alpaca_color_code(color)),
                "animal_purpose_label": _purpose_label(anm.get("animal_purpose")),
                "litters_count": litters_count,
                "offspring_started": offspring_started,
                "offspring_surviving": offspring_surviving,
                "retained_offspring_count": len(retained_ids),
                "named_offspring_count": len(named_offspring),
                "survival_pct": (
                    round((complete_surv / complete_init) * 100.0, 1)
                    if complete_init > 0
                    else None
                ),
                "avg_dressed_lbs": (
                    round(dressed_lbs_total / harv_head_total, 1)
                    if harv_head_total > 0
                    else None
                ),
                "avg_fcr": _avg_or_none(fcr_values, 2),
                "avg_cost_per_lb": _avg_or_none(cost_values, 2),
                "revenue_total": round(revenue_total, 2),
                "own_grade": own_grade,
                "own_grade_label": fiber_grade_label(own_grade) if own_grade else "",
                "own_avg_clip_lbs": own_avg_clip,
                "own_prime_pct": own_prime_pct,
                "own_clip_count": own_clip_count,
                "offspring_avg_clip_lbs": offspring_avg_clip,
                "clip_delta_vs_parent": clip_delta,
                "offspring_grades_summary": offspring_grades_summary,
                "inherited_factors": fleece_factor_labels(sorted(inherited_factor_keys)),
            }
        )

    bloodlines.sort(
        key=lambda r: (
            -r["litters_count"],
            -r["named_offspring_count"],
            -r["own_clip_count"],
            r["name"].lower(),
        )
    )

    pairings: list[dict] = []
    for (did, sid), acc in pair_acc.items():
        dam = animals_by_id.get(did, {})
        sire = animals_by_id.get(sid, {})
        dam_hid = _to_int(dam.get("herd_id"))
        sire_hid = _to_int(sire.get("herd_id"))
        herd_ids = sorted({h for h in (dam_hid, sire_hid) if h is not None})

        off_clip_vals: list[float] = []
        for oid in acc["named_offspring_ids"]:
            for sh in shearings_by_animal.get(oid, []):
                off_clip_vals.append(float(sh.get("total_lbs") or 0.0))

        c_init = acc["complete_init"]
        h_tot = acc["harv_head_total"]
        pairings.append(
            {
                "dam_id": did,
                "dam_name": str(dam.get("name") or f"Animal #{did}"),
                "dam_herd_id": dam_hid,
                "sire_id": sid,
                "sire_name": str(sire.get("name") or f"Animal #{sid}"),
                "sire_herd_id": sire_hid,
                "litters_count": acc["litters_count"],
                "named_offspring_count": len(acc["named_offspring_ids"]),
                "offspring_started": acc["offspring_started"],
                "offspring_surviving": acc["offspring_surviving"],
                "survival_pct": (
                    round((acc["complete_surv"] / c_init) * 100.0, 1) if c_init > 0 else None
                ),
                "avg_dressed_lbs": (
                    round(acc["dressed_lbs_total"] / h_tot, 1) if h_tot > 0 else None
                ),
                "avg_fcr": _avg_or_none(acc["fcr_values"], 2),
                "offspring_avg_clip_lbs": _avg_or_none(off_clip_vals, 2),
                "revenue_total": round(acc["revenue_total"], 2),
                "herd_ids": herd_ids,
            }
        )

    pairings.sort(
        key=lambda r: (
            -r["litters_count"],
            -r["named_offspring_count"],
            -r["offspring_started"],
            r["dam_name"].lower(),
            r["sire_name"].lower(),
        )
    )

    return {"bloodlines": bloodlines, "pairings": pairings}
