"""Product COGS, consumables ledger, unit conversions, SKU recipes, and margin insights."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3

from inventory.db import get_connection
from inventory.stock import fmt_qty


UNIT_FAMILIES: dict[str, dict[str, float]] = {
    "count": {"each": 1.0},
    "mass": {"g": 1.0, "kg": 1000.0, "oz": 28.349523125, "lb": 453.59237},
    "volume": {"ml": 1.0, "l": 1000.0, "fl_oz": 29.5735295625, "gal": 3785.411784},
    "length": {"in": 1.0, "ft": 12.0},
}

UNIT_OPTIONS: tuple[tuple[str, str, str], ...] = (
    ("each", "each", "count"),
    ("oz", "oz", "mass"),
    ("lb", "lb", "mass"),
    ("g", "g", "mass"),
    ("kg", "kg", "mass"),
    ("fl_oz", "fl oz", "volume"),
    ("ml", "ml", "volume"),
    ("l", "L", "volume"),
    ("gal", "gal", "volume"),
    ("in", "in", "length"),
    ("ft", "ft", "length"),
)

_UNIT_LABELS: dict[str, str] = {code: label for code, label, _ in UNIT_OPTIONS}
_UNIT_TO_FAMILY: dict[str, str] = {
    code: fam for fam, mapping in UNIT_FAMILIES.items() for code in mapping
}
_UNIT_ALIASES: dict[str, str] = {
    "ea": "each",
    "unit": "each",
    "units": "each",
    "pc": "each",
    "pcs": "each",
    "piece": "each",
    "pieces": "each",
    "gram": "g",
    "grams": "g",
    "kilogram": "kg",
    "kilograms": "kg",
    "ounce": "oz",
    "ounces": "oz",
    "pound": "lb",
    "pounds": "lb",
    "lbs": "lb",
    "milliliter": "ml",
    "milliliters": "ml",
    "liter": "l",
    "liters": "l",
    "floz": "fl_oz",
    "fl oz": "fl_oz",
    "fl.oz": "fl_oz",
    "fl. oz": "fl_oz",
    "gallon": "gal",
    "gallons": "gal",
    "inch": "in",
    "inches": "in",
    "foot": "ft",
    "feet": "ft",
}


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def normalize_unit(raw: str | None) -> str:
    """Normalize and validate a measurement unit code."""
    clean = str(raw or "each").strip().lower()
    if not clean:
        clean = "each"
    clean = _UNIT_ALIASES.get(clean, clean)
    if clean not in _UNIT_TO_FAMILY:
        raise ValueError(f"Unsupported measurement unit: {raw}")
    return clean


def unit_family(unit: str) -> str:
    return _UNIT_TO_FAMILY[normalize_unit(unit)]


def unit_label(unit: str) -> str:
    code = normalize_unit(unit)
    return _UNIT_LABELS.get(code, code)


def compatible_units(base_unit: str) -> list[dict[str, str]]:
    """Return all units in the same family as ``base_unit`` for dropdown rendering."""
    fam = unit_family(base_unit)
    return [
        {"code": code, "label": label, "family": ufam}
        for code, label, ufam in UNIT_OPTIONS
        if ufam == fam
    ]


def convert_unit(qty: float, from_unit: str, to_unit: str) -> float:
    """Convert ``qty`` between compatible units in the same measurement family."""
    u_from = normalize_unit(from_unit)
    u_to = normalize_unit(to_unit)
    f_from = _UNIT_TO_FAMILY[u_from]
    f_to = _UNIT_TO_FAMILY[u_to]
    if f_from != f_to:
        raise ValueError(
            f"Incompatible units: cannot convert {unit_label(u_from)} to {unit_label(u_to)}."
        )
    if u_from == u_to:
        return float(qty)
    factors = UNIT_FAMILIES[f_from]
    return float(qty) * (factors[u_from] / factors[u_to])


def format_mills(mills: int | float | None) -> str:
    """Format integer mills (1000 mills = $1.00) with sub-cent precision when needed."""
    val = round(float(mills or 0))
    sign = "-" if val < 0 else ""
    abs_v = abs(val)
    if abs_v % 10 != 0:
        return f"{sign}${abs_v / 1000:,.3f}"
    return f"{sign}${abs_v / 1000:,.2f}"


def dollars_to_mills(raw: str | float | int | None) -> int:
    """Parse a dollar string/number into non-negative integer mills (1000 = $1.00)."""
    if raw is None:
        return 0
    txt = str(raw).strip().replace("$", "").replace(",", "")
    if not txt:
        return 0
    try:
        val = float(txt)
    except ValueError as exc:
        raise ValueError(f"Invalid dollar amount: {raw}") from exc
    if val < 0:
        raise ValueError("Cost cannot be negative.")
    return round(val * 1000)


def _consumable_status(on_hand: float, threshold: float, track_stock: bool) -> str:
    if not track_stock:
        return "cost_only"
    if on_hand < -1e-6:
        return "count_needed"
    if abs(on_hand) <= 1e-6:
        return "out_of_stock"
    if threshold > 0 and on_hand <= threshold + 1e-6:
        return "low"
    return "in_stock"


def _enrich_consumable_row(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["base_unit"] = normalize_unit(d.get("base_unit") or "each")
    d["unit_label"] = unit_label(d["base_unit"])
    d["unit_family"] = unit_family(d["base_unit"])
    d["compatible_units"] = compatible_units(d["base_unit"])
    d["track_stock"] = bool(d.get("track_stock"))
    d["on_hand"] = fmt_qty(d.get("on_hand") or 0.0)
    d["low_stock_threshold"] = fmt_qty(d.get("low_stock_threshold") or 0.0)
    d["unit_cost_mills"] = int(d.get("unit_cost_mills") or 0)
    d["last_unit_cost_mills"] = int(d.get("last_unit_cost_mills") or 0)
    d["unit_cost_display"] = format_mills(d["unit_cost_mills"])
    d["last_unit_cost_display"] = format_mills(d["last_unit_cost_mills"])
    d["status"] = _consumable_status(
        float(d["on_hand"]), float(d["low_stock_threshold"]), d["track_stock"]
    )
    d["recipe_count"] = int(d.get("recipe_count") or 0)
    return d


def list_consumables(
    merchant_id: int, include_archived: bool = False
) -> list[dict]:
    """List workspace consumables with derived stock counts and recipe counts."""
    active_filter = "" if include_archived else " AND c.active = 1"
    conn = get_connection()
    try:
        rows = conn.execute(
            f"""
            SELECT c.*,
                   COALESCE((SELECT SUM(cl.delta) FROM consumable_ledger cl WHERE cl.consumable_id = c.id), 0) AS on_hand,
                   (SELECT COUNT(DISTINCT ri.sku_id)
                    FROM sku_recipe_items ri
                    JOIN skus s ON s.id = ri.sku_id
                    WHERE ri.consumable_id = c.id AND s.active = 1) AS recipe_count
            FROM consumables c
            WHERE c.merchant_id = ?{active_filter}
            ORDER BY c.active DESC, c.category ASC, c.name ASC, c.id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
        return [_enrich_consumable_row(r) for r in rows]
    finally:
        conn.close()


def get_consumable(merchant_id: int, consumable_id: int) -> dict | None:
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT c.*,
                   COALESCE((SELECT SUM(cl.delta) FROM consumable_ledger cl WHERE cl.consumable_id = c.id), 0) AS on_hand,
                   (SELECT COUNT(DISTINCT ri.sku_id)
                    FROM sku_recipe_items ri
                    JOIN skus s ON s.id = ri.sku_id
                    WHERE ri.consumable_id = c.id AND s.active = 1) AS recipe_count
            FROM consumables c
            WHERE c.id = ? AND c.merchant_id = ?
            """,
            (int(consumable_id), int(merchant_id)),
        ).fetchone()
        return _enrich_consumable_row(row) if row else None
    finally:
        conn.close()


def create_consumable(
    merchant_id: int,
    name: str,
    *,
    category: str = "",
    supplier: str = "",
    base_unit: str = "each",
    track_stock: bool = False,
    low_stock_threshold: float = 0.0,
    unit_cost_mills: int | None = None,
    initial_qty: float = 0.0,
    pack_qty: float | None = None,
    pack_unit: str = "",
    pack_item_cost_cents: int = 0,
    pack_shipping_cents: int = 0,
    notes: str = "",
    created_by: int | None = None,
) -> dict:
    """Create a supply/consumable from either direct unit cost or a pack purchase."""
    clean_name = str(name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Supply name is required.")
    clean_unit = normalize_unit(base_unit)
    clean_cat = str(category or "").strip()[:60]
    clean_sup = str(supplier or "").strip()[:80]
    clean_notes = str(notes or "").strip()[:400]
    thresh = max(0.0, fmt_qty(low_stock_threshold or 0.0)) if track_stock else 0.0

    used_pack = pack_qty is not None and float(pack_qty) > 0
    if used_pack:
        p_unit = normalize_unit(pack_unit or clean_unit)
        converted_qty = convert_unit(float(pack_qty), p_unit, clean_unit)
        if converted_qty <= 1e-9:
            raise ValueError("Purchase quantity must be greater than zero.")
        item_c = max(0, int(pack_item_cost_cents or 0))
        ship_c = max(0, int(pack_shipping_cents or 0))
        tot_c = item_c + ship_c
        calc_mills = max(0, round((tot_c * 10) / converted_qty))
        init_delta = fmt_qty(converted_qty) if track_stock else 0.0
    else:
        calc_mills = max(0, int(unit_cost_mills or 0))
        init_delta = fmt_qty(initial_qty or 0.0) if track_stock else 0.0

    now = _now()
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO consumables (
                merchant_id, name, category, supplier, base_unit, track_stock,
                low_stock_threshold, unit_cost_mills, last_unit_cost_mills,
                notes, active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                int(merchant_id),
                clean_name,
                clean_cat,
                clean_sup,
                clean_unit,
                1 if track_stock else 0,
                thresh,
                calc_mills,
                calc_mills,
                clean_notes,
                now,
                now,
            ),
        )
        cid = int(cur.lastrowid)
        if used_pack:
            p_unit = normalize_unit(pack_unit or clean_unit)
            item_c = max(0, int(pack_item_cost_cents or 0))
            ship_c = max(0, int(pack_shipping_cents or 0))
            tot_c = item_c + ship_c
            conn.execute(
                """
                INSERT INTO consumable_ledger (
                    merchant_id, consumable_id, delta, purchase_qty, purchase_unit,
                    item_cost_cents, shipping_cents, total_cost_cents, unit_cost_mills,
                    reason, vendor, note, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'purchase', ?, ?, ?, ?)
                """,
                (
                    int(merchant_id),
                    cid,
                    init_delta,
                    fmt_qty(float(pack_qty)),
                    p_unit,
                    item_c,
                    ship_c,
                    tot_c,
                    calc_mills,
                    clean_sup,
                    "Opening purchase",
                    created_by,
                    now,
                ),
            )
        elif (track_stock and abs(init_delta) > 1e-6) or calc_mills > 0:
            reason = "initial" if (track_stock and abs(init_delta) > 1e-6) else "price_update"
            conn.execute(
                """
                INSERT INTO consumable_ledger (
                    merchant_id, consumable_id, delta, unit_cost_mills,
                    reason, vendor, note, created_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(merchant_id),
                    cid,
                    init_delta,
                    calc_mills,
                    reason,
                    clean_sup,
                    "Initial setup",
                    created_by,
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()
    res = get_consumable(merchant_id, cid)
    assert res is not None
    return res


def update_consumable(
    merchant_id: int,
    consumable_id: int,
    *,
    name: str,
    category: str = "",
    supplier: str = "",
    base_unit: str = "each",
    track_stock: bool = False,
    low_stock_threshold: float = 0.0,
    unit_cost_mills: int | None = None,
    notes: str = "",
    created_by: int | None = None,
) -> dict:
    """Edit consumable metadata, stock tracking preference, or unit cost."""
    clean_name = str(name or "").strip()[:120]
    if not clean_name:
        raise ValueError("Supply name is required.")
    new_unit = normalize_unit(base_unit)
    clean_cat = str(category or "").strip()[:60]
    clean_sup = str(supplier or "").strip()[:80]
    clean_notes = str(notes or "").strip()[:400]
    thresh = max(0.0, fmt_qty(low_stock_threshold or 0.0)) if track_stock else 0.0
    now = _now()

    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT * FROM consumables WHERE id = ? AND merchant_id = ?",
            (int(consumable_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Supply not found.")
        old_unit = normalize_unit(row["base_unit"])
        old_cost = int(row["unit_cost_mills"] or 0)
        old_last = int(row["last_unit_cost_mills"] or 0)

        if new_unit != old_unit:
            old_fam = unit_family(old_unit)
            new_fam = unit_family(new_unit)
            if old_fam != new_fam:
                in_use = conn.execute(
                    "SELECT 1 FROM sku_recipe_items WHERE consumable_id = ? LIMIT 1",
                    (int(consumable_id),),
                ).fetchone()
                has_hist = conn.execute(
                    "SELECT 1 FROM consumable_ledger WHERE consumable_id = ? LIMIT 1",
                    (int(consumable_id),),
                ).fetchone()
                if in_use or has_hist:
                    raise ValueError(
                        "Cannot switch unit family while used in recipes or purchase history — archive and create a new supply instead."
                    )
            else:
                factor = convert_unit(1.0, old_unit, new_unit)
                old_cost = round(old_cost / factor)
                old_last = round(old_last / factor)
                conn.execute(
                    "UPDATE consumable_ledger SET delta = delta * ?, unit_cost_mills = ROUND(unit_cost_mills / ?)"
                    " WHERE consumable_id = ? AND merchant_id = ?",
                    (factor, factor, int(consumable_id), int(merchant_id)),
                )

        new_cost = old_cost
        new_last = old_last
        if unit_cost_mills is not None:
            target_mills = max(0, int(unit_cost_mills))
            if target_mills != old_cost:
                new_cost = target_mills
                new_last = target_mills
                conn.execute(
                    """
                    INSERT INTO consumable_ledger (
                        merchant_id, consumable_id, delta, unit_cost_mills,
                        reason, vendor, note, created_by, created_at
                    ) VALUES (?, ?, 0, ?, 'price_update', ?, ?, ?, ?)
                    """,
                    (
                        int(merchant_id),
                        int(consumable_id),
                        target_mills,
                        clean_sup,
                        "Manual unit cost update",
                        created_by,
                        now,
                    ),
                )

        conn.execute(
            """
            UPDATE consumables
            SET name = ?, category = ?, supplier = ?, base_unit = ?,
                track_stock = ?, low_stock_threshold = ?,
                unit_cost_mills = ?, last_unit_cost_mills = ?,
                notes = ?, updated_at = ?
            WHERE id = ? AND merchant_id = ?
            """,
            (
                clean_name,
                clean_cat,
                clean_sup,
                new_unit,
                1 if track_stock else 0,
                thresh,
                new_cost,
                new_last,
                clean_notes,
                now,
                int(consumable_id),
                int(merchant_id),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    res = get_consumable(merchant_id, consumable_id)
    assert res is not None
    return res


def record_consumable_purchase(
    merchant_id: int,
    consumable_id: int,
    *,
    quantity: float,
    unit: str = "",
    item_cost_cents: int = 0,
    shipping_cents: int = 0,
    vendor: str = "",
    note: str = "",
    created_by: int | None = None,
) -> dict:
    """Log a supply purchase and update unit cost via WAC (if tracked) or Latest Cost."""
    qty_in = float(quantity or 0)
    if qty_in <= 1e-9:
        raise ValueError("Purchase quantity must be greater than zero.")
    item_c = max(0, int(item_cost_cents or 0))
    ship_c = max(0, int(shipping_cents or 0))
    tot_c = item_c + ship_c

    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT c.*,
                   COALESCE((SELECT SUM(cl.delta) FROM consumable_ledger cl WHERE cl.consumable_id = c.id), 0) AS on_hand
            FROM consumables c
            WHERE c.id = ? AND c.merchant_id = ?
            """,
            (int(consumable_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Supply not found.")

        base_unit = normalize_unit(row["base_unit"])
        purch_unit = normalize_unit(unit or base_unit)
        base_qty = convert_unit(qty_in, purch_unit, base_unit)
        if base_qty <= 1e-9:
            raise ValueError("Converted purchase quantity must be greater than zero.")

        purchase_unit_mills = max(0, round((tot_c * 10) / base_qty))
        track_stock = bool(row["track_stock"])
        old_on_hand = float(row["on_hand"] or 0.0)
        old_cost_mills = int(row["unit_cost_mills"] or 0)

        if track_stock:
            delta = fmt_qty(base_qty)
            if old_on_hand > 1e-6:
                new_unit_mills = round(
                    (old_on_hand * old_cost_mills + base_qty * purchase_unit_mills)
                    / (old_on_hand + base_qty)
                )
            else:
                new_unit_mills = purchase_unit_mills
        else:
            delta = 0.0
            new_unit_mills = purchase_unit_mills

        now = _now()
        clean_vendor = str(vendor or "").strip()[:80] or str(row["supplier"] or "").strip()
        clean_note = str(note or "").strip()[:240]
        conn.execute(
            """
            INSERT INTO consumable_ledger (
                merchant_id, consumable_id, delta, purchase_qty, purchase_unit,
                item_cost_cents, shipping_cents, total_cost_cents, unit_cost_mills,
                reason, vendor, note, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'purchase', ?, ?, ?, ?)
            """,
            (
                int(merchant_id),
                int(consumable_id),
                delta,
                fmt_qty(qty_in),
                purch_unit,
                item_c,
                ship_c,
                tot_c,
                purchase_unit_mills,
                clean_vendor,
                clean_note,
                created_by,
                now,
            ),
        )
        conn.execute(
            """
            UPDATE consumables
            SET unit_cost_mills = ?, last_unit_cost_mills = ?,
                supplier = COALESCE(NULLIF(?, ''), supplier),
                updated_at = ?
            WHERE id = ? AND merchant_id = ?
            """,
            (
                new_unit_mills,
                purchase_unit_mills,
                clean_vendor,
                now,
                int(consumable_id),
                int(merchant_id),
            ),
        )
        conn.commit()
        return {
            "consumable_id": int(consumable_id),
            "delta": delta,
            "purchase_unit_cost_mills": purchase_unit_mills,
            "unit_cost_mills": new_unit_mills,
        }
    finally:
        conn.close()


def adjust_consumable_stock(
    merchant_id: int,
    consumable_id: int,
    *,
    mode: str,
    quantity: float,
    note: str = "",
    created_by: int | None = None,
) -> dict:
    """Set exact count or apply relative adjustment on a stock-tracked consumable."""
    clean_mode = (mode or "adjust").strip().lower()
    if clean_mode not in ("set", "adjust"):
        raise ValueError("Invalid supply stock action.")
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT c.id, c.track_stock, c.unit_cost_mills,
                   COALESCE((SELECT SUM(cl.delta) FROM consumable_ledger cl WHERE cl.consumable_id = c.id), 0) AS on_hand
            FROM consumables c
            WHERE c.id = ? AND c.merchant_id = ?
            """,
            (int(consumable_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Supply not found.")
        if not row["track_stock"]:
            raise ValueError("Enable stock tracking on this supply before adjusting counts.")

        current = float(row["on_hand"] or 0.0)
        qty_val = float(quantity or 0.0)
        delta = fmt_qty(qty_val - current) if clean_mode == "set" else fmt_qty(qty_val)
        now = _now()
        if abs(delta) > 1e-6 or clean_mode == "set":
            conn.execute(
                """
                INSERT INTO consumable_ledger (
                    merchant_id, consumable_id, delta, unit_cost_mills,
                    reason, note, created_by, created_at
                ) VALUES (?, ?, ?, ?, 'adjustment', ?, ?, ?)
                """,
                (
                    int(merchant_id),
                    int(consumable_id),
                    delta,
                    int(row["unit_cost_mills"] or 0),
                    str(note or "").strip()[:240]
                    or ("Stock count" if clean_mode == "set" else "Manual adjustment"),
                    created_by,
                    now,
                ),
            )
            conn.execute(
                "UPDATE consumables SET updated_at = ? WHERE id = ? AND merchant_id = ?",
                (now, int(consumable_id), int(merchant_id)),
            )
            conn.commit()
        return {"consumable_id": int(consumable_id), "delta": delta}
    finally:
        conn.close()


def recompute_consumable_costs_from_ledger(
    conn: sqlite3.Connection, merchant_id: int, consumable_id: int
) -> tuple[int, int]:
    """Replay consumable_ledger chronologically to recompute unit_cost_mills & last_unit_cost_mills."""
    c_row = conn.execute(
        "SELECT track_stock FROM consumables WHERE id = ? AND merchant_id = ?",
        (int(consumable_id), int(merchant_id)),
    ).fetchone()
    if not c_row:
        return 0, 0
    track_stock = bool(c_row["track_stock"])
    rows = conn.execute(
        """
        SELECT id, delta, unit_cost_mills, reason
        FROM consumable_ledger
        WHERE merchant_id = ? AND consumable_id = ?
        ORDER BY id ASC
        """,
        (int(merchant_id), int(consumable_id)),
    ).fetchall()

    on_hand = 0.0
    wac = 0
    last_cost = 0
    for r in rows:
        reason = r["reason"]
        delta = float(r["delta"] or 0.0)
        uc = int(r["unit_cost_mills"] or 0)
        if reason == "initial":
            if uc > 0:
                if track_stock and on_hand > 1e-6 and delta > 1e-6:
                    wac = round((on_hand * wac + delta * uc) / (on_hand + delta))
                else:
                    wac = uc
                last_cost = uc
            on_hand += delta
        elif reason == "purchase":
            if track_stock and delta > 1e-6:
                if on_hand > 1e-6:
                    wac = round((on_hand * wac + delta * uc) / (on_hand + delta))
                else:
                    wac = uc
            else:
                wac = uc
            last_cost = uc
            on_hand += delta
        elif reason == "price_update":
            wac = uc
            last_cost = uc
        else:
            on_hand += delta

    conn.execute(
        """
        UPDATE consumables
        SET unit_cost_mills = ?, last_unit_cost_mills = ?, updated_at = ?
        WHERE id = ? AND merchant_id = ?
        """,
        (wac, last_cost, _now(), int(consumable_id), int(merchant_id)),
    )
    return wac, last_cost


def delete_consumable_ledger_entry(merchant_id: int, entry_id: int) -> dict:
    """Delete a manual consumable_ledger row and replay remaining rows to restore costs."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, consumable_id, stock_ledger_id FROM consumable_ledger WHERE id = ? AND merchant_id = ?",
            (int(entry_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Supply activity entry not found.")
        if row["stock_ledger_id"] is not None:
            raise ValueError(
                "Cannot delete a restock supply deduction directly — remove the linked product restock entry on the Inventory page instead."
            )
        cid = int(row["consumable_id"])
        conn.execute(
            "DELETE FROM consumable_ledger WHERE id = ? AND merchant_id = ?",
            (int(entry_id), int(merchant_id)),
        )
        wac, last_cost = recompute_consumable_costs_from_ledger(conn, merchant_id, cid)
        conn.commit()
        return {
            "deleted": True,
            "entry_id": int(entry_id),
            "consumable_id": cid,
            "unit_cost_mills": wac,
            "last_unit_cost_mills": last_cost,
        }
    finally:
        conn.close()


def list_consumable_history(
    merchant_id: int, consumable_id: int, limit: int = 15
) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT cl.*,
                   COALESCE(u.display_name, u.username, 'System') AS actor
            FROM consumable_ledger cl
            LEFT JOIN users u ON u.id = cl.created_by
            WHERE cl.merchant_id = ? AND cl.consumable_id = ?
            ORDER BY cl.id DESC
            LIMIT ?
            """,
            (int(merchant_id), int(consumable_id), int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["delta"] = fmt_qty(d["delta"] or 0.0)
            d["unit_cost_display"] = format_mills(d["unit_cost_mills"] or 0)
            d["total_cost_cents"] = int(d["total_cost_cents"] or 0)
            d["can_delete"] = d["stock_ledger_id"] is None
            if d["purchase_qty"] is not None:
                d["purchase_qty"] = fmt_qty(d["purchase_qty"])
            out.append(d)
        return out
    finally:
        conn.close()


def archive_consumable(merchant_id: int, consumable_id: int, active: bool = False) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE consumables SET active = ?, updated_at = ? WHERE id = ? AND merchant_id = ?",
            (1 if active else 0, _now(), int(consumable_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def delete_consumable(merchant_id: int, consumable_id: int) -> None:
    conn = get_connection()
    try:
        used = conn.execute(
            "SELECT COUNT(*) FROM sku_recipe_items WHERE merchant_id = ? AND consumable_id = ?",
            (int(merchant_id), int(consumable_id)),
        ).fetchone()[0]
        if used:
            raise ValueError(
                "This supply is used in one or more product builds. Remove it from those builds or archive it instead."
            )
        conn.execute(
            "DELETE FROM consumables WHERE id = ? AND merchant_id = ?",
            (int(consumable_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def _sku_display_label(name: str, variant_name: str | None) -> str:
    clean_name = str(name or "").strip()
    clean_var = str(variant_name or "").strip()
    return f"{clean_name} · {clean_var}" if clean_var else clean_name


def _check_component_cycle(
    conn: sqlite3.Connection,
    merchant_id: int,
    sku_id: int,
    new_component_ids: list[int],
) -> None:
    """Raise ValueError if setting ``sku_id``'s components introduces a circular build."""
    target = int(sku_id)
    new_edges = {int(cid) for cid in new_component_ids}
    if target in new_edges:
        raise ValueError("A product cannot include itself as a component.")
    rows = conn.execute(
        "SELECT sku_id, component_sku_id FROM sku_component_items WHERE merchant_id = ?",
        (int(merchant_id),),
    ).fetchall()
    graph: dict[int, set[int]] = {}
    for r in rows:
        p = int(r["sku_id"])
        if p == target:
            continue
        graph.setdefault(p, set()).add(int(r["component_sku_id"]))
    graph[target] = new_edges

    stack = list(new_edges)
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if node == target:
            raise ValueError(
                "Circular product build detected: a component product already references this product."
            )
        if node in seen:
            continue
        seen.add(node)
        stack.extend(graph.get(node, ()))


def get_all_sku_costs_map(
    merchant_id: int, conn: sqlite3.Connection | None = None
) -> dict[int, dict]:
    """Compute live recipe, component SKU, and flat unit costs for all active SKUs."""
    owns_conn = conn is None
    c = conn if conn is not None else get_connection()
    try:
        sku_rows = c.execute(
            """
            SELECT id, name, variant_name, category, sku_code, price_cents, active,
                   cost_override_cents, zettle_cost_cents,
                   COALESCE(sell_mode, 'unit') AS sell_mode,
                   COALESCE(item_type, 'product') AS item_type
            FROM skus
            WHERE merchant_id = ? AND COALESCE(item_type, 'product') != 'fee'
            ORDER BY category ASC, name ASC, variant_name ASC
            """,
            (int(merchant_id),),
        ).fetchall()
        prof_rows = c.execute(
            "SELECT sku_id, yield_qty, flat_cost_cents, notes FROM sku_cost_profiles WHERE merchant_id = ?",
            (int(merchant_id),),
        ).fetchall()
        item_rows = c.execute(
            """
            SELECT ri.id, ri.sku_id, ri.consumable_id, ri.quantity, ri.unit,
                   c.name AS consumable_name, c.base_unit, c.track_stock,
                   c.unit_cost_mills, c.active AS consumable_active
            FROM sku_recipe_items ri
            JOIN consumables c ON c.id = ri.consumable_id
            WHERE ri.merchant_id = ?
            ORDER BY ri.id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
        comp_rows = c.execute(
            """
            SELECT id, sku_id, component_sku_id, quantity
            FROM sku_component_items
            WHERE merchant_id = ?
            ORDER BY id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
    finally:
        if owns_conn:
            c.close()

    all_skus_by_id = {int(r["id"]): dict(r) for r in sku_rows}
    active_sku_ids = [int(r["id"]) for r in sku_rows if int(r["active"] or 0) == 1]
    profs = {int(r["sku_id"]): dict(r) for r in prof_rows}
    items_by_sku: dict[int, list[dict]] = {}
    for r in item_rows:
        items_by_sku.setdefault(int(r["sku_id"]), []).append(dict(r))
    comps_by_sku: dict[int, list[dict]] = {}
    for r in comp_rows:
        comps_by_sku.setdefault(int(r["sku_id"]), []).append(dict(r))

    memo: dict[int, dict] = {}

    def _resolve(sid: int, visiting: set[int]) -> dict:
        if sid in memo:
            return memo[sid]
        if sid in visiting:
            return {
                "sku_id": sid,
                "has_build": False,
                "has_cost": False,
                "yield_qty": 1,
                "flat_cost_cents": 0,
                "notes": "",
                "recipe_cost_mills": 0,
                "unit_cost_mills": 0,
                "unit_cost_cents": 0,
                "unit_cost_display": "—",
                "items": [],
                "components": [],
                "uncosted_component_count": 0,
                "tracked_deductions": [],
                "component_deductions": [],
                "price_basis_mismatch": False,
                "profit_cents": None,
                "margin_pct": None,
            }

        s = all_skus_by_id[sid]
        prof = profs.get(sid)
        raw_items = items_by_sku.get(sid, [])
        raw_comps = comps_by_sku.get(sid, [])
        yield_qty = max(1e-6, float(prof["yield_qty"] or 1.0)) if prof else 1.0
        flat_cents = max(0, int(prof["flat_cost_cents"] or 0)) if prof else 0
        notes = str(prof["notes"] or "") if prof else ""

        batch_recipe_mills = 0.0
        parsed_items: list[dict] = []
        tracked_agg: dict[int, dict] = {}
        for it in raw_items:
            qty = float(it["quantity"] or 0.0)
            i_unit = normalize_unit(it["unit"])
            b_unit = normalize_unit(it["base_unit"])
            try:
                base_qty = convert_unit(qty, i_unit, b_unit)
            except ValueError:
                base_qty = 0.0
            c_mills = int(it["unit_cost_mills"] or 0)
            line_mills = round(base_qty * c_mills)
            batch_recipe_mills += base_qty * c_mills
            parsed_items.append(
                {
                    "consumable_id": int(it["consumable_id"]),
                    "name": it["consumable_name"],
                    "quantity": fmt_qty(qty),
                    "unit": i_unit,
                    "unit_label": unit_label(i_unit),
                    "base_unit": b_unit,
                    "base_unit_label": unit_label(b_unit),
                    "track_stock": bool(it["track_stock"]),
                    "active": bool(it["consumable_active"]),
                    "line_cost_mills": line_mills,
                    "line_cost_display": format_mills(line_mills),
                }
            )
            if it["track_stock"] and base_qty > 0:
                cid = int(it["consumable_id"])
                per_unit_base = base_qty / yield_qty
                entry = tracked_agg.setdefault(
                    cid,
                    {
                        "consumable_id": cid,
                        "name": it["consumable_name"],
                        "base_unit": b_unit,
                        "base_unit_label": unit_label(b_unit),
                        "qty_per_unit": 0.0,
                    },
                )
                entry["qty_per_unit"] += per_unit_base

        batch_comp_mills = 0.0
        parsed_components: list[dict] = []
        comp_agg: dict[int, dict] = {}
        next_visiting = visiting | {sid}
        for cr in raw_comps:
            comp_id = int(cr["component_sku_id"])
            child_sku = all_skus_by_id.get(comp_id)
            if not child_sku:
                continue
            qty = float(cr["quantity"] or 0.0)
            if qty <= 1e-9:
                continue
            child_cost = _resolve(comp_id, next_visiting)
            if child_cost.get("has_cost"):
                comp_unit_mills = int(child_cost["unit_cost_mills"] or 0)
                comp_has_cost = True
                comp_source = "recipe"
            elif child_sku.get("cost_override_cents") is not None:
                comp_unit_mills = int(child_sku["cost_override_cents"]) * 10
                comp_has_cost = True
                comp_source = "manual"
            elif child_sku.get("zettle_cost_cents") is not None:
                comp_unit_mills = int(child_sku["zettle_cost_cents"]) * 10
                comp_has_cost = True
                comp_source = "zettle"
            else:
                comp_unit_mills = 0
                comp_has_cost = False
                comp_source = "uncosted"

            line_mills = round(qty * comp_unit_mills)
            batch_comp_mills += qty * comp_unit_mills
            child_label = _sku_display_label(child_sku["name"], child_sku["variant_name"])
            child_stock_unit = "lb" if (child_sku.get("sell_mode") or "unit") == "lb_stock_lb" else "units"
            parsed_components.append(
                {
                    "component_sku_id": comp_id,
                    "name": child_label,
                    "sku_code": child_sku.get("sku_code") or "",
                    "quantity": fmt_qty(qty),
                    "stock_unit": child_stock_unit,
                    "active": bool(child_sku.get("active", 1)),
                    "unit_cost_mills": comp_unit_mills,
                    "unit_cost_display": format_mills(comp_unit_mills) if comp_has_cost else "—",
                    "has_cost": comp_has_cost,
                    "cost_source": comp_source,
                    "line_cost_mills": line_mills,
                    "line_cost_display": format_mills(line_mills) if comp_has_cost else "—",
                }
            )
            c_entry = comp_agg.setdefault(
                comp_id,
                {
                    "component_sku_id": comp_id,
                    "name": child_label,
                    "stock_unit": child_stock_unit,
                    "qty_per_unit": 0.0,
                },
            )
            c_entry["qty_per_unit"] += qty / yield_qty

        has_build = bool(parsed_items) or bool(parsed_components) or flat_cents > 0
        has_cost = bool(parsed_items) or flat_cents > 0 or any(c["has_cost"] for c in parsed_components)
        uncosted_component_count = sum(1 for c in parsed_components if not c["has_cost"])
        batch_total_mills = batch_recipe_mills + batch_comp_mills
        recipe_unit_mills = (
            round(batch_total_mills / yield_qty)
            if (parsed_items or parsed_components)
            else 0
        )
        flat_mills = flat_cents * 10
        unit_cost_mills = (recipe_unit_mills + flat_mills) if has_cost else 0
        unit_cost_cents = round(unit_cost_mills / 10) if has_cost else 0

        price_cents = int(s["price_cents"] or 0)
        sell_mode = s["sell_mode"] or "unit"
        price_basis_mismatch = sell_mode == "lb_stock_unit"
        profit_cents: int | None = None
        margin_pct: float | None = None
        if has_cost and not price_basis_mismatch and price_cents > 0:
            profit_mills = (price_cents * 10) - unit_cost_mills
            profit_cents = round(profit_mills / 10)
            margin_pct = round((profit_mills / (price_cents * 10)) * 100, 1)

        tracked_deductions = [
            {**v, "qty_per_unit": round(v["qty_per_unit"], 6)}
            for v in tracked_agg.values()
        ]
        component_deductions = [
            {**v, "qty_per_unit": round(v["qty_per_unit"], 6)}
            for v in comp_agg.values()
        ]
        res = {
            "sku_id": sid,
            "has_build": has_build,
            "has_cost": has_cost,
            "yield_qty": fmt_qty(yield_qty),
            "flat_cost_cents": flat_cents,
            "notes": notes,
            "recipe_cost_mills": recipe_unit_mills,
            "unit_cost_mills": unit_cost_mills,
            "unit_cost_cents": unit_cost_cents,
            "unit_cost_display": format_mills(unit_cost_mills) if has_cost else "—",
            "items": parsed_items,
            "components": parsed_components,
            "uncosted_component_count": uncosted_component_count,
            "tracked_deductions": tracked_deductions,
            "component_deductions": component_deductions,
            "price_basis_mismatch": price_basis_mismatch,
            "profit_cents": profit_cents,
            "margin_pct": margin_pct,
        }
        memo[sid] = res
        return res

    return {sid: _resolve(sid, set()) for sid in active_sku_ids}


def save_sku_recipe(
    merchant_id: int,
    sku_id: int,
    *,
    yield_qty: float = 1.0,
    flat_cost_cents: int = 0,
    notes: str = "",
    items: list[dict] | None = None,
    components: list[dict] | None = None,
) -> dict:
    """Save or clear a product build (supplies, component SKUs, yield, and flat cost) for a SKU."""
    clean_yield = float(yield_qty or 1.0)
    if clean_yield <= 1e-6:
        raise ValueError("Batch yield must be greater than zero.")
    clean_flat = max(0, int(flat_cost_cents or 0))
    clean_notes = str(notes or "").strip()[:400]
    raw_items = items or []
    raw_components = components or []

    conn = get_connection()
    try:
        sku = conn.execute(
            "SELECT id FROM skus WHERE id = ? AND merchant_id = ?",
            (int(sku_id), int(merchant_id)),
        ).fetchone()
        if not sku:
            raise ValueError("Product SKU not found.")

        validated_lines: list[tuple[int, float, str]] = []
        for it in raw_items:
            cid_raw = it.get("consumable_id")
            if not cid_raw:
                continue
            cid = int(cid_raw)
            qty = float(it.get("quantity") or 0)
            if qty <= 1e-9:
                continue
            c_row = conn.execute(
                "SELECT id, name, base_unit FROM consumables WHERE id = ? AND merchant_id = ?",
                (cid, int(merchant_id)),
            ).fetchone()
            if not c_row:
                raise ValueError(f"Unknown supply #{cid}.")
            u = normalize_unit(it.get("unit") or c_row["base_unit"])
            convert_unit(qty, u, c_row["base_unit"])
            validated_lines.append((cid, fmt_qty(qty), u))

        validated_components: list[tuple[int, float]] = []
        for comp in raw_components:
            comp_raw = comp.get("component_sku_id")
            if not comp_raw:
                continue
            comp_id = int(comp_raw)
            qty = float(comp.get("quantity") or 0)
            if qty <= 1e-9:
                continue
            s_row = conn.execute(
                "SELECT id FROM skus WHERE id = ? AND merchant_id = ? AND COALESCE(item_type, 'product') != 'fee'",
                (comp_id, int(merchant_id)),
            ).fetchone()
            if not s_row:
                raise ValueError(f"Unknown component product #{comp_id}.")
            validated_components.append((comp_id, fmt_qty(qty)))

        if validated_components:
            _check_component_cycle(
                conn,
                int(merchant_id),
                int(sku_id),
                [cid for cid, _ in validated_components],
            )

        conn.execute(
            "DELETE FROM sku_recipe_items WHERE merchant_id = ? AND sku_id = ?",
            (int(merchant_id), int(sku_id)),
        )
        conn.execute(
            "DELETE FROM sku_component_items WHERE merchant_id = ? AND sku_id = ?",
            (int(merchant_id), int(sku_id)),
        )
        if not validated_lines and not validated_components and clean_flat == 0:
            conn.execute(
                "DELETE FROM sku_cost_profiles WHERE merchant_id = ? AND sku_id = ?",
                (int(merchant_id), int(sku_id)),
            )
        else:
            now = _now()
            conn.execute(
                """
                INSERT INTO sku_cost_profiles (sku_id, merchant_id, yield_qty, flat_cost_cents, notes, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(sku_id) DO UPDATE SET
                    yield_qty = excluded.yield_qty,
                    flat_cost_cents = excluded.flat_cost_cents,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (
                    int(sku_id),
                    int(merchant_id),
                    fmt_qty(clean_yield),
                    clean_flat,
                    clean_notes,
                    now,
                ),
            )
            for cid, qty, u in validated_lines:
                conn.execute(
                    """
                    INSERT INTO sku_recipe_items (merchant_id, sku_id, consumable_id, quantity, unit)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (int(merchant_id), int(sku_id), cid, qty, u),
                )
            for comp_id, qty in validated_components:
                conn.execute(
                    """
                    INSERT INTO sku_component_items (merchant_id, sku_id, component_sku_id, quantity)
                    VALUES (?, ?, ?, ?)
                    """,
                    (int(merchant_id), int(sku_id), comp_id, qty),
                )
        conn.commit()
    finally:
        conn.close()
    return get_all_sku_costs_map(merchant_id).get(int(sku_id), {})


def copy_sku_recipe(merchant_id: int, source_sku_id: int, target_sku_id: int) -> dict:
    """Copy a recipe, component products, and flat cost profile from one active SKU to another."""
    if int(source_sku_id) == int(target_sku_id):
        raise ValueError("Choose a different product to copy from.")
    costs = get_all_sku_costs_map(merchant_id)
    src = costs.get(int(source_sku_id))
    if not src or (not src.get("has_build") and not src.get("has_cost")):
        raise ValueError("Source product has no recipe or cost configured yet.")
    return save_sku_recipe(
        merchant_id,
        int(target_sku_id),
        yield_qty=float(src["yield_qty"]),
        flat_cost_cents=int(src["flat_cost_cents"]),
        notes=src["notes"],
        items=[
            {
                "consumable_id": it["consumable_id"],
                "quantity": it["quantity"],
                "unit": it["unit"],
            }
            for it in src["items"]
        ],
        components=[
            {
                "component_sku_id": c["component_sku_id"],
                "quantity": c["quantity"],
            }
            for c in src.get("components", [])
        ],
    )


def _resolve_single_sku_unit_cost_mills(
    conn: sqlite3.Connection,
    merchant_id: int,
    sku_id: int,
    visiting: set[int],
) -> tuple[bool, int]:
    """Recursively resolve (has_cost, unit_cost_mills) for a single SKU inside an open connection."""
    sid = int(sku_id)
    if sid in visiting:
        return False, 0
    prof = conn.execute(
        "SELECT yield_qty, flat_cost_cents FROM sku_cost_profiles WHERE sku_id = ? AND merchant_id = ?",
        (sid, int(merchant_id)),
    ).fetchone()
    items = conn.execute(
        """
        SELECT ri.quantity, ri.unit, c.base_unit, c.unit_cost_mills
        FROM sku_recipe_items ri
        JOIN consumables c ON c.id = ri.consumable_id
        WHERE ri.sku_id = ? AND ri.merchant_id = ?
        """,
        (sid, int(merchant_id)),
    ).fetchall()
    comps = conn.execute(
        """
        SELECT ci.component_sku_id, ci.quantity, k.cost_override_cents, k.zettle_cost_cents
        FROM sku_component_items ci
        JOIN skus k ON k.id = ci.component_sku_id
        WHERE ci.sku_id = ? AND ci.merchant_id = ? AND COALESCE(k.item_type, 'product') != 'fee'
        """,
        (sid, int(merchant_id)),
    ).fetchall()
    if not prof and not items and not comps:
        return False, 0
    flat_cents = max(0, int(prof["flat_cost_cents"] or 0)) if prof else 0
    yield_qty = max(1e-6, float(prof["yield_qty"] or 1.0)) if prof else 1.0

    batch_mills = 0.0
    for it in items:
        try:
            b_qty = convert_unit(float(it["quantity"] or 0.0), it["unit"], it["base_unit"])
        except ValueError:
            b_qty = 0.0
        batch_mills += b_qty * int(it["unit_cost_mills"] or 0)

    any_comp_costed = False
    next_visiting = visiting | {sid}
    for cr in comps:
        c_qty = float(cr["quantity"] or 0.0)
        if c_qty <= 1e-9:
            continue
        c_has, c_mills = _resolve_single_sku_unit_cost_mills(
            conn, int(merchant_id), int(cr["component_sku_id"]), next_visiting
        )
        if c_has:
            any_comp_costed = True
            batch_mills += c_qty * c_mills
        elif cr["cost_override_cents"] is not None:
            any_comp_costed = True
            batch_mills += c_qty * int(cr["cost_override_cents"]) * 10
        elif cr["zettle_cost_cents"] is not None:
            any_comp_costed = True
            batch_mills += c_qty * int(cr["zettle_cost_cents"]) * 10

    has_cost = bool(items) or flat_cents > 0 or any_comp_costed
    if not has_cost:
        return False, 0
    recipe_unit_mills = round(batch_mills / yield_qty) if (items or comps) else 0
    return True, recipe_unit_mills + (flat_cents * 10)


def snapshot_sku_unit_cost_mills(
    conn: sqlite3.Connection, merchant_id: int, sku_id: int | None
) -> int | None:
    """Return current unit_cost_mills for a SKU when COGS is enabled & costed, else None."""
    if not sku_id:
        return None
    m_row = conn.execute(
        "SELECT cogs_enabled FROM merchants WHERE id = ?",
        (int(merchant_id),),
    ).fetchone()
    if not m_row or not int(m_row["cogs_enabled"] or 0):
        return None
    has_cost, unit_mills = _resolve_single_sku_unit_cost_mills(
        conn, int(merchant_id), int(sku_id), set()
    )
    return unit_mills if has_cost else None


def deduct_recipe_components_for_restock(
    conn: sqlite3.Connection,
    merchant_id: int,
    sku_id: int,
    restock_qty: float,
    stock_ledger_id: int,
    *,
    sku_label: str = "",
    created_by: int | None = None,
) -> list[dict]:
    """Deduct direct component SKUs for a combination-product restock inside an open transaction."""
    qty = float(restock_qty or 0.0)
    if qty <= 1e-6:
        return []
    prof = conn.execute(
        "SELECT yield_qty FROM sku_cost_profiles WHERE sku_id = ? AND merchant_id = ?",
        (int(sku_id), int(merchant_id)),
    ).fetchone()
    yield_qty = max(1e-6, float(prof["yield_qty"] or 1.0)) if prof else 1.0
    rows = conn.execute(
        """
        SELECT ci.component_sku_id, ci.quantity,
               k.name, k.variant_name, COALESCE(k.sell_mode, 'unit') AS sell_mode
        FROM sku_component_items ci
        JOIN skus k ON k.id = ci.component_sku_id
        WHERE ci.merchant_id = ? AND ci.sku_id = ?
        ORDER BY ci.id ASC
        """,
        (int(merchant_id), int(sku_id)),
    ).fetchall()
    if not rows:
        return []

    agg: dict[int, dict] = {}
    for r in rows:
        c_qty = float(r["quantity"] or 0.0)
        if c_qty <= 1e-9:
            continue
        cid = int(r["component_sku_id"])
        stock_unit = "lb" if (r["sell_mode"] or "unit") == "lb_stock_lb" else "units"
        entry = agg.setdefault(
            cid,
            {
                "component_sku_id": cid,
                "name": _sku_display_label(r["name"], r["variant_name"]),
                "stock_unit": stock_unit,
                "deduct_qty": 0.0,
            },
        )
        entry["deduct_qty"] += (c_qty / yield_qty) * qty

    now = _now()
    note_txt = (
        f"Assembled {fmt_qty(qty)} × {sku_label}".strip()
        if sku_label
        else f"Assembled {fmt_qty(qty)} units"
    )[:240]
    deducted: list[dict] = []
    for entry in agg.values():
        d_qty = fmt_qty(entry["deduct_qty"])
        if d_qty <= 1e-6:
            continue
        conn.execute(
            """
            INSERT INTO stock_ledger (
                merchant_id, sku_id, delta, reason, note, parent_ledger_id, created_by, created_at
            ) VALUES (?, ?, ?, 'adjustment', ?, ?, ?, ?)
            """,
            (
                int(merchant_id),
                entry["component_sku_id"],
                -d_qty,
                note_txt,
                int(stock_ledger_id),
                created_by,
                now,
            ),
        )
        deducted.append(
            {
                "component_sku_id": entry["component_sku_id"],
                "name": entry["name"],
                "qty": d_qty,
                "unit_label": entry["stock_unit"],
            }
        )
    return deducted


def deduct_recipe_supplies_for_restock(
    conn: sqlite3.Connection,
    merchant_id: int,
    sku_id: int,
    restock_qty: float,
    stock_ledger_id: int,
    *,
    sku_label: str = "",
    created_by: int | None = None,
) -> list[dict]:
    """Deduct stock-tracked recipe supplies for a finished-SKU restock inside an open transaction."""
    qty = float(restock_qty or 0.0)
    if qty <= 1e-6:
        return []
    prof = conn.execute(
        "SELECT yield_qty FROM sku_cost_profiles WHERE sku_id = ? AND merchant_id = ?",
        (int(sku_id), int(merchant_id)),
    ).fetchone()
    yield_qty = max(1e-6, float(prof["yield_qty"] or 1.0)) if prof else 1.0
    rows = conn.execute(
        """
        SELECT ri.consumable_id, ri.quantity, ri.unit,
               c.name, c.base_unit, c.track_stock, c.unit_cost_mills
        FROM sku_recipe_items ri
        JOIN consumables c ON c.id = ri.consumable_id
        WHERE ri.merchant_id = ? AND ri.sku_id = ? AND c.track_stock = 1
        ORDER BY ri.id ASC
        """,
        (int(merchant_id), int(sku_id)),
    ).fetchall()
    if not rows:
        return []

    agg: dict[int, dict] = {}
    for r in rows:
        try:
            base_qty = convert_unit(float(r["quantity"] or 0.0), r["unit"], r["base_unit"])
        except ValueError:
            continue
        if base_qty <= 1e-9:
            continue
        cid = int(r["consumable_id"])
        entry = agg.setdefault(
            cid,
            {
                "consumable_id": cid,
                "name": r["name"],
                "base_unit": normalize_unit(r["base_unit"]),
                "unit_cost_mills": int(r["unit_cost_mills"] or 0),
                "deduct_qty": 0.0,
            },
        )
        entry["deduct_qty"] += (base_qty / yield_qty) * qty

    now = _now()
    note_txt = (
        f"Restocked {fmt_qty(qty)} × {sku_label}".strip()
        if sku_label
        else f"Restocked {fmt_qty(qty)} units"
    )[:240]
    deducted: list[dict] = []
    for entry in agg.values():
        d_qty = fmt_qty(entry["deduct_qty"])
        if d_qty <= 1e-6:
            continue
        conn.execute(
            """
            INSERT INTO consumable_ledger (
                merchant_id, consumable_id, delta, unit_cost_mills,
                reason, note, stock_ledger_id, created_by, created_at
            ) VALUES (?, ?, ?, ?, 'production', ?, ?, ?, ?)
            """,
            (
                int(merchant_id),
                entry["consumable_id"],
                -d_qty,
                entry["unit_cost_mills"],
                note_txt,
                int(stock_ledger_id),
                created_by,
                now,
            ),
        )
        conn.execute(
            "UPDATE consumables SET updated_at = ? WHERE id = ? AND merchant_id = ?",
            (now, entry["consumable_id"], int(merchant_id)),
        )
        deducted.append(
            {
                "consumable_id": entry["consumable_id"],
                "name": entry["name"],
                "qty": d_qty,
                "unit_label": unit_label(entry["base_unit"]),
            }
        )
    return deducted


def cogs_insights(
    merchant_id: int,
    since_iso: str,
    until_iso: str,
    tz,
    utc_windows: list[tuple[str, str]] | None = None,
) -> dict:
    """Compute COGS, Gross Profit, Margin %, per-product breakdown, and daily COGS map."""
    from inventory.sales import _window_filter

    win_sql, win_args = _window_filter(utc_windows, alias="s")
    conn = get_connection()
    try:
        sku_costs = get_all_sku_costs_map(merchant_id, conn=conn)
        rows = conn.execute(
            f"""
            SELECT si.sale_id, si.sku_id, si.name_snapshot, si.quantity,
                   si.unit_price_cents, si.unit_cost_mills, s.occurred_at,
                   COALESCE(k.sell_mode, 'unit') AS sell_mode,
                   COALESCE(k.item_type, 'product') AS item_type
            FROM sale_items si
            JOIN sales s ON s.id = si.sale_id
            LEFT JOIN skus k ON k.id = si.sku_id
            WHERE s.merchant_id = ? AND s.status = 'completed'
              AND COALESCE(k.item_type, 'product') != 'fee'
              AND s.occurred_at >= ? AND s.occurred_at < ?{win_sql}
            ORDER BY s.occurred_at ASC, si.id ASC
            """,
            [int(merchant_id), since_iso, until_iso, *win_args],
        ).fetchall()
    finally:
        conn.close()

    total_revenue_cents = 0
    costed_revenue_cents = 0
    uncosted_revenue_cents = 0
    total_cogs_cents = 0
    snapshotted_lines = 0
    estimated_lines = 0
    by_local_date: dict[str, dict] = {}
    by_prod: dict[tuple[int | None, str], dict] = {}

    for r in rows:
        qty = float(r["quantity"] or 0.0)
        sell_mode = r["sell_mode"] or "unit"
        unit_qty = 1.0 if sell_mode == "lb_stock_unit" else qty
        rev_cents = round(qty * int(r["unit_price_cents"] or 0))
        total_revenue_cents += rev_cents

        sid = int(r["sku_id"]) if r["sku_id"] is not None else None
        snap_mills = r["unit_cost_mills"]
        cost_mills: int | None = None
        is_estimated = False
        if snap_mills is not None:
            cost_mills = int(snap_mills)
        elif sid is not None and sku_costs.get(sid, {}).get("has_cost"):
            cost_mills = int(sku_costs[sid]["unit_cost_mills"])
            is_estimated = True

        dt = datetime.fromisoformat(str(r["occurred_at"]).replace("Z", "")[:19]).replace(
            tzinfo=timezone.utc
        )
        ld = dt.astimezone(tz).date().isoformat()

        name = str(r["name_snapshot"] or "Item")
        p_key = (sid, name)
        prod = by_prod.setdefault(
            p_key,
            {
                "sku_id": sid,
                "name": name,
                "units": 0.0,
                "revenue_cents": 0,
                "costed_revenue_cents": 0,
                "cogs_cents": 0,
                "has_cost": False,
                "has_estimated": False,
                "has_uncosted": False,
            },
        )
        prod["units"] += unit_qty
        prod["revenue_cents"] += rev_cents

        if cost_mills is not None:
            line_cogs = round((cost_mills * unit_qty) / 10.0)
            costed_revenue_cents += rev_cents
            total_cogs_cents += line_cogs
            if is_estimated:
                estimated_lines += 1
                prod["has_estimated"] = True
            else:
                snapshotted_lines += 1
            prod["has_cost"] = True
            prod["costed_revenue_cents"] += rev_cents
            prod["cogs_cents"] += line_cogs

            day_entry = by_local_date.setdefault(
                ld, {"cogs_cents": 0, "costed_rev_cents": 0, "has_cost": True}
            )
            day_entry["cogs_cents"] += line_cogs
            day_entry["costed_rev_cents"] += rev_cents
        else:
            uncosted_revenue_cents += rev_cents
            prod["has_uncosted"] = True

    prod_list: list[dict] = []
    for p in by_prod.values():
        p["units"] = fmt_qty(p["units"])
        if p["has_cost"]:
            c_rev = p["costed_revenue_cents"]
            p["profit_cents"] = c_rev - p["cogs_cents"]
            p["margin_pct"] = (
                round((p["profit_cents"] / c_rev) * 100, 1) if c_rev > 0 else None
            )
            p["partial_cost"] = c_rev < p["revenue_cents"]
        else:
            p["profit_cents"] = None
            p["margin_pct"] = None
            p["partial_cost"] = False
        prod_list.append(p)

    prod_list.sort(
        key=lambda x: (
            0 if x["has_cost"] else 1,
            -(x["profit_cents"] if x["profit_cents"] is not None else 0),
            -x["revenue_cents"],
        )
    )

    has_any_costed = (snapshotted_lines + estimated_lines) > 0
    gross_profit_cents = costed_revenue_cents - total_cogs_cents
    gross_margin_pct = (
        round((gross_profit_cents / costed_revenue_cents) * 100, 1)
        if has_any_costed and costed_revenue_cents > 0
        else None
    )
    coverage_pct = (
        round((costed_revenue_cents / total_revenue_cents) * 100, 1)
        if total_revenue_cents > 0
        else 0.0
    )

    return {
        "has_any_costed": has_any_costed,
        "total_revenue_cents": total_revenue_cents,
        "costed_revenue_cents": costed_revenue_cents,
        "uncosted_revenue_cents": uncosted_revenue_cents,
        "total_cogs_cents": total_cogs_cents,
        "gross_profit_cents": gross_profit_cents,
        "gross_margin_pct": gross_margin_pct,
        "coverage_pct": coverage_pct,
        "has_estimated": estimated_lines > 0,
        "estimated_line_count": estimated_lines,
        "snapshotted_line_count": snapshotted_lines,
        "costed_sku_count": sum(1 for v in sku_costs.values() if v["has_cost"]),
        "total_sku_count": len(sku_costs),
        "by_product": prod_list,
        "by_local_date": by_local_date,
    }
