"""Stock ledger queries. On hand is always derived from the ledger."""

from datetime import datetime
import secrets

from inventory.db import get_connection
from shared.media import (
    check_merchant_media_quota,
    clamp_focal,
    normalize_fit_mode,
    process_uploaded_image,
)


SELL_MODES = ("unit", "lb_stock_unit", "lb_stock_lb")
ITEM_TYPES = ("product", "fee")


def set_sku_photo(
    merchant_id: int,
    sku_id: int,
    data: bytes,
    *,
    focal_x: object = 50.0,
    focal_y: object = 50.0,
    fit_mode: str | None = "cover",
) -> str:
    """Validate, compress, and store a SKU photo in SQLite, returning the new photo_version."""
    mime, processed = process_uploaded_image(data, "sku")
    fx = clamp_focal(focal_x, default=50.0)
    fy = clamp_focal(focal_y, default=50.0)
    fm = normalize_fit_mode(fit_mode, default="cover")
    byte_size = len(processed)
    version = secrets.token_hex(4)
    now = datetime.utcnow().isoformat(timespec="seconds")
    conn = get_connection()
    try:
        owner = conn.execute(
            "SELECT id FROM skus WHERE id = ? AND merchant_id = ?",
            (int(sku_id), int(merchant_id)),
        ).fetchone()
        if not owner:
            raise ValueError(f"Unknown SKU {sku_id}.")
        prev = conn.execute(
            """
            SELECT CASE WHEN byte_size > 0 THEN byte_size ELSE COALESCE(length(data), 0) END AS old_size
            FROM sku_photos
            WHERE sku_id = ? AND merchant_id = ?
            """,
            (int(sku_id), int(merchant_id)),
        ).fetchone()
        old_size = int(prev["old_size"] or 0) if prev else 0
        check_merchant_media_quota(conn, merchant_id, byte_size, replacing_bytes=old_size)
        conn.execute(
            """
            INSERT INTO sku_photos (
                sku_id, merchant_id, content_type, data, updated_at,
                focal_x, focal_y, fit_mode, local_override, source_url, byte_size
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, '', ?)
            ON CONFLICT(sku_id) DO UPDATE SET
                content_type = excluded.content_type,
                data = excluded.data,
                updated_at = excluded.updated_at,
                focal_x = excluded.focal_x,
                focal_y = excluded.focal_y,
                fit_mode = excluded.fit_mode,
                local_override = 1,
                source_url = '',
                byte_size = excluded.byte_size
            """,
            (int(sku_id), int(merchant_id), mime, processed, now, fx, fy, fm, byte_size),
        )
        conn.execute(
            "UPDATE skus SET photo_version = ? WHERE id = ? AND merchant_id = ?",
            (version, int(sku_id), int(merchant_id)),
        )
        conn.commit()
        return version
    finally:
        conn.close()


def update_sku_photo_framing(
    merchant_id: int,
    sku_id: int,
    focal_x: object = None,
    focal_y: object = None,
    fit_mode: str | None = None,
) -> dict:
    """Update focal point and object-fit mode for an existing SKU photo."""
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT p.sku_id, p.focal_x, p.focal_y, p.fit_mode
            FROM sku_photos p
            JOIN skus s ON s.id = p.sku_id
            WHERE p.sku_id = ? AND p.merchant_id = ? AND s.merchant_id = ?
            """,
            (int(sku_id), int(merchant_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("SKU photo not found.")
        cur_fx = clamp_focal(row["focal_x"], default=50.0)
        cur_fy = clamp_focal(row["focal_y"], default=50.0)
        cur_fm = normalize_fit_mode(row["fit_mode"], default="cover")

        new_fx = (
            clamp_focal(focal_x, default=cur_fx)
            if focal_x is not None and str(focal_x).strip() != ""
            else cur_fx
        )
        new_fy = (
            clamp_focal(focal_y, default=cur_fy)
            if focal_y is not None and str(focal_y).strip() != ""
            else cur_fy
        )
        new_fm = (
            normalize_fit_mode(fit_mode, default=cur_fm)
            if fit_mode is not None and str(fit_mode).strip() != ""
            else cur_fm
        )
        now = datetime.utcnow().isoformat(timespec="seconds")
        conn.execute(
            """
            UPDATE sku_photos
            SET focal_x = ?, focal_y = ?, fit_mode = ?, updated_at = ?
            WHERE sku_id = ? AND merchant_id = ?
            """,
            (new_fx, new_fy, new_fm, now, int(sku_id), int(merchant_id)),
        )
        conn.commit()
        return {
            "sku_id": int(sku_id),
            "focal_x": new_fx,
            "focal_y": new_fy,
            "fit_mode": new_fm,
        }
    finally:
        conn.close()


def delete_sku_photo(merchant_id: int, sku_id: int) -> None:
    """Remove a SKU photo and clear its photo_version."""
    conn = get_connection()
    try:
        conn.execute(
            "DELETE FROM sku_photos WHERE sku_id = ? AND merchant_id = ?",
            (int(sku_id), int(merchant_id)),
        )
        conn.execute(
            "UPDATE skus SET photo_version = '' WHERE id = ? AND merchant_id = ?",
            (int(sku_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def get_sku_photo(sku_id: int) -> dict | None:
    """Return photo bytes and visibility metadata for authorization checks."""
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT p.sku_id, p.merchant_id, p.content_type, p.data,
                   COALESCE(p.focal_x, 50) AS focal_x,
                   COALESCE(p.focal_y, 50) AS focal_y,
                   COALESCE(NULLIF(p.fit_mode, ''), 'cover') AS fit_mode,
                   COALESCE(p.local_override, 1) AS local_override,
                   COALESCE(p.source_url, '') AS source_url,
                   CASE WHEN p.byte_size > 0 THEN p.byte_size ELSE COALESCE(length(p.data), 0) END AS byte_size,
                   s.photo_version, s.active, COALESCE(s.listed_on_shop, 0) AS listed_on_shop,
                   COALESCE(m.shop_enabled, 0) AS shop_enabled,
                   COALESCE(ms.site_enabled, 0) AS site_enabled
            FROM sku_photos p
            JOIN skus s ON s.id = p.sku_id
            JOIN merchants m ON m.id = p.merchant_id
            LEFT JOIN merchant_sites ms ON ms.merchant_id = p.merchant_id
            WHERE p.sku_id = ?
            """,
            (int(sku_id),),
        ).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def fmt_qty(val: float | int) -> int | float:
    r = round(float(val or 0), 3)
    return int(r) if r == int(r) else r


def stock_status(on_hand: float, threshold: float) -> str:
    if on_hand < -1e-6:
        return "count_needed"
    if abs(on_hand) <= 1e-6:
        return "out_of_stock"
    if on_hand <= threshold + 1e-6:
        return "low"
    return "in_stock"


def add_ledger_entry(
    merchant_id: int,
    sku_id: int,
    delta: float,
    reason: str,
    note: str = "",
    created_by: int | None = None,
) -> int:
    from datetime import datetime

    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO stock_ledger"
            " (merchant_id, sku_id, delta, reason, note, created_by, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                int(merchant_id),
                int(sku_id),
                fmt_qty(delta),
                reason,
                note,
                created_by,
                datetime.utcnow().isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def set_stock_count(
    merchant_id: int,
    sku_id: int,
    new_on_hand: float,
    note: str = "",
    created_by: int | None = None,
) -> int | float:
    """Set exact on-hand count for a SKU by appending a delta entry. Returns delta."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT COALESCE(SUM(l.delta), 0) AS on_hand,"
            " COUNT(l.id) AS entry_count"
            " FROM skus s LEFT JOIN stock_ledger l ON l.sku_id = s.id"
            " WHERE s.id = ? AND s.merchant_id = ?"
            " GROUP BY s.id",
            (int(sku_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError(f"Unknown SKU {sku_id}.")
        current = float(row["on_hand"])
        reason = "initial" if int(row["entry_count"]) == 0 else "adjustment"
    finally:
        conn.close()
    delta = fmt_qty(float(new_on_hand) - current)
    if abs(delta) > 1e-6 or reason == "initial":
        add_ledger_entry(
            merchant_id, sku_id, delta, reason, note or "Stock count", created_by
        )
    return delta


def set_low_stock_threshold(
    merchant_id: int, sku_id: int, threshold: float
) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skus SET low_stock_threshold = ?"
            " WHERE id = ? AND merchant_id = ?",
            (max(0, fmt_qty(threshold)), int(sku_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def set_sell_mode(merchant_id: int, sku_id: int, sell_mode: str) -> None:
    if sell_mode not in SELL_MODES:
        raise ValueError(f"Invalid sell mode: {sell_mode}")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skus SET sell_mode = ? WHERE id = ? AND merchant_id = ?",
            (sell_mode, int(sku_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def set_quick_sale_visibility(
    merchant_id: int, sku_id: int, show: bool
) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skus SET show_in_quick_sale = ?"
            " WHERE id = ? AND merchant_id = ?",
            (1 if show else 0, int(sku_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def set_shop_listing(merchant_id: int, sku_id: int, listed: bool) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skus SET listed_on_shop = ?"
            " WHERE id = ? AND merchant_id = ?",
            (1 if listed else 0, int(sku_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def bulk_set_shop_listing(
    merchant_id: int, listed_sku_ids: list[int] | set[int]
) -> None:
    """Set listed_on_shop=1 for active non-fee SKUs in listed_sku_ids, 0 for others."""
    ids = sorted({int(x) for x in listed_sku_ids if int(x) > 0})
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skus SET listed_on_shop = 0"
            " WHERE merchant_id = ? AND active = 1"
            " AND COALESCE(item_type, 'product') != 'fee'",
            (int(merchant_id),),
        )
        if ids:
            marks = ",".join("?" * len(ids))
            conn.execute(
                "UPDATE skus SET listed_on_shop = 1"
                f" WHERE merchant_id = ? AND active = 1"
                f" AND COALESCE(item_type, 'product') != 'fee'"
                f" AND id IN ({marks})",
                [int(merchant_id), *ids],
            )
        conn.commit()
    finally:
        conn.close()


def set_item_type(merchant_id: int, sku_id: int, item_type: str) -> None:
    if item_type not in ITEM_TYPES:
        raise ValueError(f"Invalid item type: {item_type}")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skus SET item_type = ? WHERE id = ? AND merchant_id = ?",
            (item_type, int(sku_id), int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def set_cost_override(
    merchant_id: int, sku_id: int, cost_cents: int | None
) -> None:
    if cost_cents is not None and int(cost_cents) < 0:
        raise ValueError("Unit cost must be $0.00 or more.")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE skus SET cost_override_cents = ? WHERE id = ? AND merchant_id = ?",
            (
                None if cost_cents is None else int(cost_cents),
                int(sku_id),
                int(merchant_id),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def list_stock(merchant_id: int, include_fees: bool = False) -> list[dict]:
    """Active SKUs with derived on-hand quantity, status, and cost/value breakdown."""
    fee_filter = "" if include_fees else " AND COALESCE(s.item_type, 'product') != 'fee'"
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT s.*, COALESCE(SUM(l.delta), 0) AS on_hand,"
            " COALESCE(p.focal_x, 50) AS photo_focal_x,"
            " COALESCE(p.focal_y, 50) AS photo_focal_y,"
            " COALESCE(NULLIF(p.fit_mode, ''), 'cover') AS photo_fit_mode,"
            " COALESCE(p.local_override, 1) AS photo_local_override"
            " FROM skus s"
            " LEFT JOIN stock_ledger l ON l.sku_id = s.id"
            " LEFT JOIN sku_photos p ON p.sku_id = s.id"
            f" WHERE s.merchant_id = ? AND s.active = 1{fee_filter}"
            " GROUP BY s.id ORDER BY s.category, s.name, s.variant_name",
            (int(merchant_id),),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        d = dict(r)
        d["on_hand"] = fmt_qty(d["on_hand"])
        d["low_stock_threshold"] = fmt_qty(d["low_stock_threshold"])
        d["sell_mode"] = d.get("sell_mode") or "unit"
        d["item_type"] = d.get("item_type") or "product"
        d["listed_on_shop"] = bool(d.get("listed_on_shop", 0))
        d["photo_version"] = str(d.get("photo_version") or "")
        d["photo_focal_x"] = clamp_focal(d.get("photo_focal_x"), default=50.0)
        d["photo_focal_y"] = clamp_focal(d.get("photo_focal_y"), default=50.0)
        d["photo_fit_mode"] = normalize_fit_mode(d.get("photo_fit_mode"), default="cover")
        d["photo_local_override"] = (
            int(d["photo_local_override"])
            if d.get("photo_local_override") is not None
            else 1
        )
        d["stock_unit"] = "lb" if d["sell_mode"] == "lb_stock_lb" else "units"
        d["status"] = stock_status(d["on_hand"], d["low_stock_threshold"])
        d["zettle_cost_cents"] = (
            int(d["zettle_cost_cents"])
            if d.get("zettle_cost_cents") is not None
            else None
        )
        d["cost_override_cents"] = (
            int(d["cost_override_cents"])
            if d.get("cost_override_cents") is not None
            else None
        )
        d["cost_cents"] = (
            d["cost_override_cents"]
            if d["cost_override_cents"] is not None
            else d["zettle_cost_cents"]
        )
        d["cost_source"] = (
            "manual"
            if d["cost_override_cents"] is not None
            else ("zettle" if d["zettle_cost_cents"] is not None else "")
        )
        qty_pos = max(float(d["on_hand"]), 0.0)
        is_valued = d["sell_mode"] != "lb_stock_unit"
        d["is_valued"] = is_valued
        d["stock_value_cents"] = (
            round(qty_pos * int(d.get("price_cents") or 0)) if is_valued else 0
        )
        d["stock_cost_cents"] = (
            round(qty_pos * int(d["cost_cents"]))
            if (is_valued and d["cost_cents"] is not None)
            else 0
        )
        out.append(d)
    return out


def summarize_stock_valuation(rows: list[dict]) -> dict:
    """Aggregate retail value, cost, and estimated net across in-stock valued SKUs."""
    in_stock_rows = [r for r in rows if float(r["on_hand"]) > 0]
    valued_rows = [r for r in in_stock_rows if r["is_valued"]]
    value_cents = sum(int(r["stock_value_cents"]) for r in valued_rows)
    cost_cents = sum(int(r["stock_cost_cents"]) for r in valued_rows)
    net_cents = value_cents - cost_cents
    margin_pct = (
        round((net_cents / value_cents) * 100.0, 1) if value_cents > 0 else None
    )
    return {
        "value_cents": value_cents,
        "cost_cents": cost_cents,
        "net_cents": net_cents,
        "margin_pct": margin_pct,
        "valued_count": len(valued_rows),
        "missing_cost_count": sum(
            1 for r in valued_rows if r["cost_cents"] is None
        ),
        "excluded_lb_unit_count": sum(
            1 for r in in_stock_rows if not r["is_valued"]
        ),
    }


def list_sku_history(merchant_id: int, sku_id: int, limit: int = 8) -> list[dict]:
    """Recent ledger entries for a single SKU, newest first."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT l.id, l.delta, l.reason, l.note, l.sale_item_id, l.parent_ledger_id, l.created_at,
                   COALESCE(u.display_name, u.username, 'Zettle sync') AS actor
            FROM stock_ledger l
            LEFT JOIN users u ON u.id = l.created_by
            WHERE l.merchant_id = ? AND l.sku_id = ?
            ORDER BY l.id DESC
            LIMIT ?
            """,
            (int(merchant_id), int(sku_id), int(limit)),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["delta"] = fmt_qty(d["delta"])
            d["can_delete"] = d["sale_item_id"] is None and d["parent_ledger_id"] is None
            out.append(d)
        return out
    finally:
        conn.close()


def delete_manual_stock_entry(merchant_id: int, entry_id: int) -> dict:
    """Remove a manual stock_ledger row (never sale-linked or assembly-child deductions)."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT id, sku_id, delta, reason, sale_item_id, parent_ledger_id, note FROM stock_ledger WHERE id = ? AND merchant_id = ?",
            (int(entry_id), int(merchant_id)),
        ).fetchone()
        if not row:
            raise ValueError("Stock adjustment entry not found.")
        if row["sale_item_id"] is not None:
            raise ValueError(
                "Cannot delete a sale stock deduction directly — void or delete the sale on the Sales page instead."
            )
        if row["parent_ledger_id"] is not None:
            raise ValueError(
                "Cannot delete a component assembly deduction directly — remove the linked restock entry on the assembled product instead."
            )
        conn.execute(
            "UPDATE market_day_items SET closeout_ledger_id = NULL WHERE closeout_ledger_id = ?",
            (int(entry_id),),
        )
        conn.execute(
            "UPDATE shop_order_items SET stock_ledger_id = NULL WHERE stock_ledger_id = ?",
            (int(entry_id),),
        )
        cl_cur = conn.execute(
            "DELETE FROM consumable_ledger WHERE stock_ledger_id = ? AND merchant_id = ?",
            (int(entry_id), int(merchant_id)),
        )
        reversed_supplies = int(cl_cur.rowcount or 0)
        comp_cur = conn.execute(
            "DELETE FROM stock_ledger WHERE parent_ledger_id = ? AND merchant_id = ?",
            (int(entry_id), int(merchant_id)),
        )
        reversed_components = int(comp_cur.rowcount or 0)
        conn.execute(
            "DELETE FROM stock_ledger WHERE id = ? AND merchant_id = ?",
            (int(entry_id), int(merchant_id)),
        )
        conn.commit()
        return {
            "deleted": True,
            "entry_id": int(entry_id),
            "sku_id": int(row["sku_id"]),
            "delta": fmt_qty(row["delta"]),
            "reversed_supplies": reversed_supplies,
            "reversed_components": reversed_components,
        }
    finally:
        conn.close()
