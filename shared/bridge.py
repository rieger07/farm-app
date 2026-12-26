"""Cross-app database helpers bridging Homestead Planner and Iron Ledger tables."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import math
import os
import sqlite3
from urllib.parse import quote, urlsplit

from shared.crypto import decrypt_token
from shared.db.connection import get_connection
from shared.merchants import resolve_merchant_tz
from shared.ntfy import DEFAULT_NTFY_URL, send_ntfy_message_async
from shared.tz import active_tz, local_date_to_utc_iso, utc_to_local


HOMESTEAD_PAYMENT_METHODS = ("cash", "venmo", "paypal", "card", "check")
DEFAULT_FARM_BASE_URL = "https://farm.ironcladsystems.dev"


def normalize_homestead_payment_method(value: str | None) -> str:
    """Validate and normalize a Homestead payment method (empty string clears tag)."""
    clean = str(value or "").strip().lower()
    if not clean:
        return ""
    if clean not in HOMESTEAD_PAYMENT_METHODS:
        raise ValueError(f"Unsupported payment method: {value}")
    return clean


def _get_merchant_owner_user_id(
    conn: sqlite3.Connection, merchant_id: int
) -> int | None:
    """Resolve the primary Homestead owner user_id for ``merchant_id``."""
    row = conn.execute(
        """
        SELECT user_id
        FROM merchant_members
        WHERE merchant_id = ?
        ORDER BY CASE role WHEN 'owner' THEN 0 WHEN 'manager' THEN 1 ELSE 2 END,
                 created_at ASC, user_id ASC
        LIMIT 1
        """,
        (int(merchant_id),),
    ).fetchone()
    return int(row["user_id"]) if row else None


def _safe_iso_date(raw: str | None) -> str | None:
    txt = str(raw or "").strip()[:10]
    if len(txt) != 10:
        return None
    try:
        date.fromisoformat(txt)
        return txt
    except ValueError:
        return None


def _safe_pm(raw: str | None) -> str:
    clean = str(raw or "").strip().lower()
    return clean if clean in HOMESTEAD_PAYMENT_METHODS else ""


def _format_homestead_species_label(raw_species: str | None) -> str:
    """Normalize a Homestead batch species string into a clean cross-year display label."""
    low = str(raw_species or "").strip().lower()
    if not low:
        return "Livestock"
    if any(k in low for k in ("chicken", "cornish", "broiler", "ranger", "poultry")):
        return "Chicken"
    if "turkey" in low:
        return "Turkey"
    if "kunekune" in low:
        return "Kunekune Pig"
    if any(k in low for k in ("pig", "hog", "swine", "pork")):
        return "Pig"
    if "duck" in low:
        return "Duck"
    if "goose" in low:
        return "Goose"
    if any(k in low for k in ("sheep", "lamb")):
        return "Lamb / Sheep"
    if "goat" in low:
        return "Goat"
    if any(k in low for k in ("beef", "cattle", "steer")):
        return "Beef"
    return str(raw_species).strip().title()


def _resolve_harvest_timestamp(
    paid_at: str | None,
    pickup_date: str | None,
    harvest_date: str | None,
    tz,
) -> tuple[str, str, str, str]:
    """Return (local_date, sort_ts, occurred_at, time_label) for a paid bird."""
    target_tz = tz if tz is not None else timezone.utc
    raw_paid = str(paid_at or "").strip()
    if raw_paid:
        if len(raw_paid) == 10:
            iso_paid = _safe_iso_date(raw_paid)
            if iso_paid:
                return (
                    iso_paid,
                    f"{iso_paid}T12:00:00",
                    f"{iso_paid}T12:00:00",
                    "Farm pickup",
                )
        try:
            dt = datetime.fromisoformat(raw_paid.replace("Z", ""))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            local_dt = dt.astimezone(target_tz)
            return (
                local_dt.date().isoformat(),
                local_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds"),
                local_dt.strftime("%-I:%M %p").lower(),
            )
        except ValueError:
            pass
    d_str = _safe_iso_date(pickup_date) or _safe_iso_date(harvest_date) or "1970-01-01"
    return (
        d_str,
        f"{d_str}T12:00:00",
        f"{d_str}T12:00:00",
        "Farm pickup",
    )


def list_active_ledger_skus(
    merchant_id: int | None = None,
    prefer_keywords: tuple[str, ...] = ("egg",),
) -> list[dict]:
    """List active non-fee Iron Ledger SKUs ordered with keyword-matching products first."""
    m_clause = " AND k.merchant_id = ?" if merchant_id is not None else ""
    params: list[object] = [int(merchant_id)] if merchant_id is not None else []
    kws = tuple(str(kw).strip().lower() for kw in (prefer_keywords or ()) if str(kw).strip())
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT k.id, k.merchant_id, k.name, k.variant_name, k.price_cents,
                   COALESCE(m.name, 'Merchant #' || k.merchant_id) AS merchant_name,
                   COALESCE((SELECT SUM(delta) FROM stock_ledger l WHERE l.sku_id = k.id), 0) AS on_hand
            FROM skus k
            LEFT JOIN merchants m ON m.id = k.merchant_id
            WHERE k.active = 1 AND COALESCE(k.item_type, 'product') != 'fee'{m_clause}
            ORDER BY k.name ASC, k.id ASC
            """,
            tuple(params),
        ).fetchall()
        out = []
        for r in rows:
            label = r["name"] + (f" · {r['variant_name']}" if r["variant_name"] else "")
            out.append(
                {
                    "id": int(r["id"]),
                    "merchant_id": int(r["merchant_id"]),
                    "merchant_name": r["merchant_name"],
                    "name": r["name"],
                    "variant_name": r["variant_name"] or "",
                    "label": label,
                    "price_cents": int(r["price_cents"] or 0),
                    "on_hand": float(r["on_hand"] or 0.0),
                }
            )
        out.sort(
            key=lambda item: (
                0
                if any(kw in f"{item['name']} {item['variant_name']}".lower() for kw in kws)
                else 1,
                item["name"].lower(),
                item["id"],
            )
        )
        return out


def _append_ledger_entry(
    sku_id: int,
    delta: float,
    *,
    reason: str,
    note: str = "",
    created_by: int | None = None,
    created_at: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[int | None, int | None]:
    """Append a stock_ledger entry for an existing SKU. Returns (sku_id, ledger_entry_id)."""
    owns_conn = conn is None
    c = conn if conn is not None else get_connection()
    ts = created_at or datetime.utcnow().isoformat(timespec="seconds")
    try:
        sku_row = c.execute(
            "SELECT id, merchant_id FROM skus WHERE id = ?",
            (int(sku_id),),
        ).fetchone()
        if not sku_row:
            return None, None
        cur = c.execute(
            """
            INSERT INTO stock_ledger (
                merchant_id, sku_id, delta, reason, note, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(sku_row["merchant_id"]),
                int(sku_id),
                delta,
                reason,
                str(note or "").strip(),
                int(created_by) if created_by is not None else None,
                ts,
            ),
        )
        if owns_conn:
            c.commit()
        return int(sku_id), int(cur.lastrowid)
    finally:
        if owns_conn:
            c.close()


def restock_ledger_sku(
    sku_id: int,
    delta: float,
    note: str = "",
    created_by: int | None = None,
    created_at: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[int | None, int | None]:
    """Append a 'restock' stock_ledger entry for an existing SKU. Returns (sku_id, ledger_entry_id)."""
    return _append_ledger_entry(
        sku_id,
        delta,
        reason="restock",
        note=note,
        created_by=created_by,
        created_at=created_at,
        conn=conn,
    )


def adjust_ledger_sku(
    sku_id: int,
    delta: float,
    note: str = "",
    created_by: int | None = None,
    created_at: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[int | None, int | None]:
    """Append an 'adjustment' stock_ledger entry for an existing SKU. Returns (sku_id, ledger_entry_id)."""
    return _append_ledger_entry(
        sku_id,
        delta,
        reason="adjustment",
        note=note,
        created_by=created_by,
        created_at=created_at,
        conn=conn,
    )


def delete_ledger_entry(
    ledger_entry_id: int,
    conn: sqlite3.Connection | None = None,
) -> None:
    """Remove a specific stock_ledger row (used when undoing a carton pack)."""
    owns_conn = conn is None
    c = conn if conn is not None else get_connection()
    try:
        c.execute("DELETE FROM stock_ledger WHERE id = ?", (int(ledger_entry_id),))
        if owns_conn:
            c.commit()
    finally:
        if owns_conn:
            c.close()


def get_sku_completed_sales_summary(
    sku_id: int,
    conn: sqlite3.Connection | None = None,
    *,
    year: int | None = None,
    since_date: str | None = None,
    tz=None,
) -> tuple[float, float]:
    """Return (units_sold, revenue_dollars) across completed sales for a SKU."""
    owns_conn = conn is None
    c = conn if conn is not None else get_connection()
    target_tz = active_tz(tz)
    clauses: list[str] = []
    params: list[object] = [int(sku_id)]
    if year is not None:
        yr_start = local_date_to_utc_iso(date(int(year), 1, 1), target_tz)
        yr_end = local_date_to_utc_iso(date(int(year) + 1, 1, 1), target_tz)
        clauses.append(" AND s.occurred_at >= ? AND s.occurred_at < ?")
        params.extend([yr_start, yr_end])
    if since_date:
        try:
            sd = date.fromisoformat(str(since_date)[:10])
            clauses.append(" AND s.occurred_at >= ?")
            params.append(local_date_to_utc_iso(sd, target_tz))
        except ValueError:
            clauses.append(" AND substr(s.occurred_at, 1, 10) >= ?")
            params.append(str(since_date)[:10])
    extra_clause = "".join(clauses)
    try:
        row = c.execute(
            f"""
            SELECT COALESCE(SUM(si.quantity), 0) AS qty,
                   COALESCE(SUM(si.quantity * si.unit_price_cents), 0) AS rev_cents
            FROM sale_items si
            JOIN sales s ON s.id = si.sale_id
            WHERE si.sku_id = ? AND s.status = 'completed'{extra_clause}
            """,
            tuple(params),
        ).fetchone()
        qty = round(float(row["qty"] or 0.0), 1)
        rev = round(float(row["rev_cents"] or 0.0) / 100.0, 2)
        return qty, rev
    finally:
        if owns_conn:
            c.close()


def delete_user_account(
    user_id: int, acting_user_id: int | None = None
) -> None:
    """Delete a user account and clean up Homestead & Core child rows atomically."""
    if acting_user_id is not None and int(user_id) == int(acting_user_id):
        raise ValueError("You cannot delete your own account.")
    with get_connection() as conn:
        target = conn.execute(
            "SELECT id, is_admin FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        if not target:
            raise ValueError("User not found.")
        if target["is_admin"]:
            admins = conn.execute(
                "SELECT COUNT(*) FROM users WHERE is_admin = 1"
            ).fetchone()[0]
            if admins <= 1:
                raise ValueError("Cannot delete the last Super Admin.")
        # Legacy batches.user_id lacks an FK constraint; child batch tables cascade on batches(id).
        conn.execute("DELETE FROM batches WHERE user_id = ?", (int(user_id),))
        conn.execute("DELETE FROM users WHERE id = ?", (int(user_id),))
        conn.commit()


def list_ledger_market_day_costs(
    merchant_id: int | None, tax_year: int | None = None
) -> list[dict]:
    """Read-only Iron Ledger market booth/travel fees for Schedule F Tax Books."""
    if not merchant_id:
        return []
    params: list[object] = [int(merchant_id)]
    year_clause = ""
    if tax_year is not None:
        year_clause = " AND substr(md.market_date, 1, 4) = ?"
        params.append(str(int(tax_year)))
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT md.id, md.market_date, mp.name AS marketplace_name,
                   mp.location, md.booth_fee_cents, md.travel_cost_cents, md.notes
            FROM market_days md
            JOIN marketplaces mp ON mp.id = md.marketplace_id
            WHERE md.merchant_id = ?
              AND (md.booth_fee_cents > 0 OR md.travel_cost_cents > 0)
              {year_clause}
            ORDER BY md.market_date DESC, md.id DESC
            """,
            tuple(params),
        ).fetchall()
        out = []
        for r in rows:
            booth = round(float(r["booth_fee_cents"] or 0) / 100.0, 2)
            travel = round(float(r["travel_cost_cents"] or 0) / 100.0, 2)
            out.append(
                {
                    "id": int(r["id"]),
                    "market_date": str(r["market_date"] or "")[:10],
                    "marketplace_name": str(r["marketplace_name"] or "Market"),
                    "location": str(r["location"] or ""),
                    "booth_fee_dollars": booth,
                    "travel_cost_dollars": travel,
                    "total_dollars": round(booth + travel, 2),
                    "notes": str(r["notes"] or ""),
                }
            )
        return out


def get_ledger_sales_summary_by_year(
    merchant_id: int | None, tax_year: int | None = None, tz=None
) -> dict:
    """Read-only completed Iron Ledger POS sales summary (and active years)."""
    if not merchant_id:
        return {"total_dollars": 0.0, "sale_count": 0, "years": []}
    target_tz = resolve_merchant_tz(merchant_id, tz)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT occurred_at, total_cents
            FROM sales
            WHERE merchant_id = ? AND status = 'completed'
            """,
            (int(merchant_id),),
        ).fetchall()
    years: set[int] = set()
    total_cents = 0.0
    cnt = 0
    for r in rows:
        occ = str(r["occurred_at"] or "").strip()
        try:
            local_yr: int | None = utc_to_local(occ, target_tz).year
        except ValueError:
            yr_str = occ[:4]
            local_yr = int(yr_str) if yr_str.isdigit() and len(yr_str) == 4 else None
        if local_yr is not None:
            years.add(local_yr)
        if tax_year is None or local_yr == int(tax_year):
            total_cents += float(r["total_cents"] or 0.0)
            cnt += 1
    return {
        "total_dollars": round(total_cents / 100.0, 2),
        "sale_count": cnt,
        "years": sorted(years),
    }


def get_ledger_monthly_sales(
    merchant_id: int | None, year: int | None = None, tz=None
) -> dict[str, float]:
    """Read-only completed Iron Ledger POS sales totals grouped by YYYY-MM."""
    if not merchant_id:
        return {}
    target_tz = resolve_merchant_tz(merchant_id, tz)
    params: list[object] = [int(merchant_id)]
    year_clause = ""
    if year is not None:
        yr_start = local_date_to_utc_iso(date(int(year), 1, 1), target_tz)
        yr_end = local_date_to_utc_iso(date(int(year) + 1, 1, 1), target_tz)
        year_clause = " AND occurred_at >= ? AND occurred_at < ?"
        params.extend([yr_start, yr_end])
    with get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT occurred_at, total_cents
            FROM sales
            WHERE merchant_id = ? AND status = 'completed'{year_clause}
            """,
            tuple(params),
        ).fetchall()
    totals_cents: dict[str, float] = {}
    for r in rows:
        occ = str(r["occurred_at"] or "").strip()
        try:
            ym = utc_to_local(occ, target_tz).strftime("%Y-%m")
        except ValueError:
            ym = occ[:7]
        if len(ym) == 7 and ym[4] == "-":
            totals_cents[ym] = totals_cents.get(ym, 0.0) + float(r["total_cents"] or 0.0)
    return {ym: round(cents / 100.0, 2) for ym, cents in totals_cents.items()}


def list_homestead_paid_transactions(
    merchant_id: int | None,
    date_from: str | None = None,
    date_to: str | None = None,
    tz=None,
) -> list[dict]:
    """Read paid Homestead harvest & bulk sales live for Iron Ledger display (no DB duplication)."""
    if not merchant_id:
        return []
    target_tz = resolve_merchant_tz(merchant_id, tz)
    with get_connection() as conn:
        owner_uid = _get_merchant_owner_user_id(conn, int(merchant_id))
        if owner_uid is None:
            return []

        harvest_rows = conn.execute(
            """
            SELECT bh.id, bh.batch_id, bh.customer_id, bh.harvest_date, bh.head_count,
                   bh.dressed_lbs, bh.actual_sale_price, bh.payment_status, bh.pickup_status,
                   COALESCE(bh.payment_method, '') AS payment_method,
                   COALESCE(bh.paid_at, '') AS paid_at,
                   COALESCE(bh.notes, '') AS notes,
                   b.name AS batch_name, COALESCE(b.species, '') AS species, b.sale_price_per_lb,
                   COALESCE(b.pickup_date, '') AS pickup_date,
                   COALESCE(c.name, '') AS customer_name
            FROM batch_harvests bh
            JOIN batches b ON b.id = bh.batch_id
            LEFT JOIN customers c ON c.id = bh.customer_id
            WHERE b.user_id = ?
              AND COALESCE(bh.for_sale, 1) = 1
              AND NOT EXISTS (SELECT 1 FROM harvest_shares hs0 WHERE hs0.harvest_id = bh.id)
              AND (
                LOWER(COALESCE(bh.payment_status, '')) = 'paid'
                OR LOWER(COALESCE(bh.pickup_status, '')) = 'picked_up'
                OR bh.actual_sale_price IS NOT NULL
              )
            ORDER BY bh.id ASC
            """,
            (owner_uid,),
        ).fetchall()

        share_rows = conn.execute(
            """
            SELECT hs.id, hs.harvest_id, hs.batch_id, hs.customer_id,
                   hs.share_slot, hs.share_fraction, hs.share_weight_lbs,
                   hs.actual_sale_price, hs.payment_status, hs.pickup_status,
                   COALESCE(hs.payment_method, '') AS payment_method,
                   COALESCE(hs.paid_at, '') AS paid_at,
                   COALESCE(hs.cut_sheet_notes, '') AS notes,
                   bh.harvest_date, bh.dressed_lbs AS carcass_lbs,
                   COALESCE(bh.animal_label, '') AS animal_label,
                   COALESCE(bh.weight_basis, 'hanging') AS weight_basis,
                   b.name AS batch_name, COALESCE(b.species, '') AS species, b.sale_price_per_lb,
                   COALESCE(b.pickup_date, '') AS pickup_date,
                   COALESCE(c.name, '') AS customer_name
            FROM harvest_shares hs
            JOIN batch_harvests bh ON bh.id = hs.harvest_id
            JOIN batches b ON b.id = hs.batch_id
            LEFT JOIN customers c ON c.id = hs.customer_id
            WHERE b.user_id = ?
              AND COALESCE(hs.for_sale, 1) = 1
              AND (
                LOWER(COALESCE(hs.payment_status, '')) = 'paid'
                OR LOWER(COALESCE(hs.pickup_status, '')) = 'picked_up'
              )
            ORDER BY hs.id ASC
            """,
            (owner_uid,),
        ).fetchall()

        batch_sale_rows = conn.execute(
            """
            SELECT bs.id, bs.batch_id, bs.entry_date, bs.allocation_type,
                   COALESCE(bs.head_count, 0) AS head_count,
                   bs.weight_lbs, bs.revenue,
                   COALESCE(bs.payment_method, '') AS payment_method,
                   COALESCE(bs.notes, '') AS notes,
                   b.name AS batch_name, COALESCE(b.species, '') AS species,
                   COALESCE(c.name, '') AS customer_name
            FROM batch_sales bs
            JOIN batches b ON b.id = bs.batch_id
            LEFT JOIN customers c ON c.id = bs.customer_id
            WHERE b.user_id = ? AND bs.allocation_type IN ('Customer Sale', 'Live Sale')
            ORDER BY bs.entry_date DESC, bs.id DESC
            """,
            (owner_uid,),
        ).fetchall()

    def _accumulate_group(
        buckets: dict[tuple, dict],
        key: tuple,
        *,
        record_type: str,
        rec_id: int,
        batch_id: int,
        bname: str,
        species: str = "",
        customer_name: str,
        local_date: str,
        occurred_at: str,
        sort_ts: str,
        time_label: str,
        pm: str,
        price_cents: int,
        qty: int,
        lbs: float,
        item_name: str,
        source_id: str | None = None,
    ) -> None:
        grp = buckets.get(key)
        if grp is None:
            grp = {
                "source": "homestead",
                "record_type": record_type,
                "record_ids": [],
                "batch_id": batch_id,
                "batch_name": bname,
                "species": str(species or ""),
                "species_label": _format_homestead_species_label(species),
                "customer_name": customer_name or "Walk-in / Unassigned",
                "date_str": local_date,
                "occurred_at": occurred_at,
                "sort_ts": sort_ts,
                "time_label": time_label,
                "total_cents": 0,
                "units": 0,
                "total_lbs": 0.0,
                "pay_method": pm,
                "pay_label": pm.capitalize() if pm else "Untagged",
                "payment_type": pm,
                "status": "completed",
                "cash_received_cents": None,
                "change_cents": None,
                "items": [],
            }
            if source_id:
                grp["source_id"] = source_id
            buckets[key] = grp

        grp["record_ids"].append(rec_id)
        grp["total_cents"] += price_cents
        grp["units"] += qty
        grp["total_lbs"] = round(grp["total_lbs"] + lbs, 2)
        if sort_ts > grp["sort_ts"]:
            grp["sort_ts"] = sort_ts
            grp["occurred_at"] = occurred_at
            grp["time_label"] = time_label
        grp["items"].append(
            {
                "id": rec_id,
                "name_snapshot": item_name,
                "quantity": qty,
                "unit_price_cents": price_cents,
                "subtotal_cents": price_cents,
                "is_fee": False,
            }
        )

    grouped_harvests: dict[tuple, dict] = {}
    for r in harvest_rows:
        local_date, sort_ts, occurred_at, time_label = _resolve_harvest_timestamp(
            r["paid_at"], r["pickup_date"], r["harvest_date"], target_tz
        )
        if date_from and local_date < date_from:
            continue
        if date_to and local_date > date_to:
            continue

        pm = _safe_pm(r["payment_method"])
        lbs = round(float(r["dressed_lbs"] or 0.0), 2)
        if r["actual_sale_price"] is not None:
            amt_dollars = float(r["actual_sale_price"] or 0.0)
        else:
            amt_dollars = round(lbs * float(r["sale_price_per_lb"] or 0.0), 2)
        price_cents = int(round(max(0.0, amt_dollars) * 100))
        qty = max(1, int(r["head_count"] or 1))
        note = str(r["notes"] or "").strip()
        bname = str(r["batch_name"] or "Batch")
        item_name = f"{bname} · {lbs:.2f} lb" + (f" ({note})" if note else "")

        cid = int(r["customer_id"]) if r["customer_id"] else None
        key = ("harvest", int(r["batch_id"]), cid, local_date, pm) if cid is not None else ("harvest_single", int(r["id"]))
        _accumulate_group(
            grouped_harvests,
            key,
            record_type="harvest",
            rec_id=int(r["id"]),
            batch_id=int(r["batch_id"]),
            bname=bname,
            species=str(r["species"] or ""),
            customer_name=str(r["customer_name"] or "").strip(),
            local_date=local_date,
            occurred_at=occurred_at,
            sort_ts=sort_ts,
            time_label=time_label,
            pm=pm,
            price_cents=price_cents,
            qty=qty,
            lbs=lbs,
            item_name=item_name,
        )

    grouped_shares: dict[tuple, dict] = {}
    for r in share_rows:
        local_date, sort_ts, occurred_at, time_label = _resolve_harvest_timestamp(
            r["paid_at"], r["pickup_date"], r["harvest_date"], target_tz
        )
        if date_from and local_date < date_from:
            continue
        if date_to and local_date > date_to:
            continue

        pm = _safe_pm(r["payment_method"])
        if r["share_weight_lbs"] is not None:
            lbs = round(max(0.0, float(r["share_weight_lbs"])), 2)
        else:
            lbs = round(max(0.0, float(r["carcass_lbs"] or 0.0)) * float(r["share_fraction"] or 1.0), 2)
        if r["actual_sale_price"] is not None:
            amt_dollars = float(r["actual_sale_price"] or 0.0)
        else:
            amt_dollars = round(lbs * float(r["sale_price_per_lb"] or 0.0), 2)
        price_cents = int(round(max(0.0, amt_dollars) * 100))

        slot_raw = str(r["share_slot"] or "").strip().lower()
        slot_lbl = "Half A" if slot_raw == "half_a" else ("Half B" if slot_raw == "half_b" else "Whole")
        carcass_lbl = str(r["animal_label"] or "").strip() or f"Carcass #{int(r['harvest_id'])}"
        basis = str(r["weight_basis"] or "hanging").strip().lower()
        note = str(r["notes"] or "").strip()
        bname = str(r["batch_name"] or "Batch")
        item_name = f"{bname} · {carcass_lbl} {slot_lbl} · {lbs:.1f} lb {basis}" + (f" ({note})" if note else "")

        cid = int(r["customer_id"]) if r["customer_id"] else None
        key = ("share", int(r["batch_id"]), cid, local_date, pm) if cid is not None else ("share_single", int(r["id"]))
        cid_key = cid if cid is not None else f"unassigned_{int(r['id'])}"
        _accumulate_group(
            grouped_shares,
            key,
            record_type="share",
            rec_id=int(r["id"]),
            batch_id=int(r["batch_id"]),
            bname=bname,
            species=str(r["species"] or ""),
            customer_name=str(r["customer_name"] or "").strip(),
            local_date=local_date,
            occurred_at=occurred_at,
            sort_ts=sort_ts,
            time_label=time_label,
            pm=pm,
            price_cents=price_cents,
            qty=1,
            lbs=lbs,
            item_name=item_name,
            source_id=f"homestead:share:{int(r['batch_id'])}:{cid_key}:{local_date}:{pm}",
        )

    out: list[dict] = []
    for grp in grouped_harvests.values():
        grp["id"] = f"H-{grp['record_ids'][0]}"
        grp["record_ids_csv"] = ",".join(str(x) for x in grp["record_ids"])
        out.append(grp)
    for grp in grouped_shares.values():
        grp["id"] = f"HS-{grp['record_ids'][0]}"
        grp["record_ids_csv"] = ",".join(str(x) for x in grp["record_ids"])
        out.append(grp)

    for r in batch_sale_rows:
        d_str = _safe_iso_date(r["entry_date"]) or "1970-01-01"
        if date_from and d_str < date_from:
            continue
        if date_to and d_str > date_to:
            continue
        pm = _safe_pm(r["payment_method"])
        is_live = str(r["allocation_type"] or "") == "Live Sale"
        lbs = round(float(r["weight_lbs"] or 0.0), 2)
        price_cents = int(round(max(0.0, float(r["revenue"] or 0.0)) * 100))
        note = str(r["notes"] or "").strip()
        bname = str(r["batch_name"] or "Batch")
        if is_live:
            units = max(1, int(r["head_count"] or 1))
            cust_lbl = str(r["customer_name"] or "").strip() or "Live Animal Sale"
            item_name = f"{bname} · {units} live head sold" + (f" ({note})" if note else "")
            time_lbl = "Live sale"
        else:
            units = 1
            cust_lbl = str(r["customer_name"] or "").strip() or "Bulk Customer Sale"
            item_name = f"{bname} · {lbs:.2f} lb bulk sale" + (f" ({note})" if note else "")
            time_lbl = "Batch sale"
        b_sp = str(r["species"] or "")
        out.append(
            {
                "id": f"BS-{int(r['id'])}",
                "source": "homestead",
                "record_type": "batch_sale",
                "record_ids": [int(r["id"])],
                "record_ids_csv": str(int(r["id"])),
                "batch_id": int(r["batch_id"]),
                "batch_name": bname,
                "species": b_sp,
                "species_label": _format_homestead_species_label(b_sp),
                "customer_name": cust_lbl,
                "date_str": d_str,
                "occurred_at": f"{d_str}T12:00:00",
                "sort_ts": f"{d_str}T12:00:00",
                "time_label": time_lbl,
                "total_cents": price_cents,
                "units": units,
                "total_lbs": lbs,
                "pay_method": pm,
                "pay_label": pm.capitalize() if pm else "Untagged",
                "payment_type": pm,
                "status": "completed",
                "cash_received_cents": None,
                "change_cents": None,
                "items": [
                    {
                        "id": int(r["id"]),
                        "name_snapshot": item_name,
                        "quantity": units,
                        "unit_price_cents": price_cents,
                        "subtotal_cents": price_cents,
                        "is_fee": False,
                    }
                ],
            }
        )

    out.sort(key=lambda t: (t["sort_ts"], t["record_ids"][0]), reverse=True)
    return out


def update_homestead_transaction_payment_method(
    merchant_id: int,
    record_type: str,
    record_ids: list[int],
    payment_method: str | None,
) -> int:
    """Update payment_method on workspace-owned Homestead harvest or bulk sale rows."""
    pm = normalize_homestead_payment_method(payment_method)
    ids = [int(x) for x in record_ids if int(x) > 0]
    if not ids:
        raise ValueError("No transaction records selected.")

    with get_connection() as conn:
        owner_uid = _get_merchant_owner_user_id(conn, int(merchant_id))
        if owner_uid is None:
            raise ValueError("Workspace owner not found.")
        marks = ",".join("?" * len(ids))
        if record_type == "harvest":
            cur = conn.execute(
                f"""
                UPDATE batch_harvests
                SET payment_method = ?
                WHERE id IN ({marks})
                  AND batch_id IN (SELECT id FROM batches WHERE user_id = ?)
                """,
                [pm, *ids, owner_uid],
            )
        elif record_type == "batch_sale":
            cur = conn.execute(
                f"""
                UPDATE batch_sales
                SET payment_method = ?
                WHERE id IN ({marks})
                  AND allocation_type IN ('Customer Sale', 'Live Sale')
                  AND batch_id IN (SELECT id FROM batches WHERE user_id = ?)
                """,
                [pm, *ids, owner_uid],
            )
        elif record_type == "share":
            cur = conn.execute(
                f"""
                UPDATE harvest_shares
                SET payment_method = ?
                WHERE id IN ({marks})
                  AND batch_id IN (SELECT id FROM batches WHERE user_id = ?)
                """,
                [pm, *ids, owner_uid],
            )
        else:
            raise ValueError("Invalid Homestead record type.")
        conn.commit()
        if not cur.rowcount:
            raise ValueError("Homestead transaction was not found in this workspace.")
        return int(cur.rowcount)


def notify_merchant_ntfy_async(
    merchant_id: int,
    title: str,
    message: str,
    *,
    click_url: str = "",
    tags: str = "shopping_cart,package",
) -> None:
    """Send an async ntfy push notification using the workspace owner's ntfy settings."""
    if not merchant_id:
        return
    with get_connection() as conn:
        owner_uid = _get_merchant_owner_user_id(conn, int(merchant_id))
        if owner_uid is None:
            return
        rows = conn.execute(
            """
            SELECT key, value
            FROM user_settings
            WHERE user_id = ? AND key IN ('ntfy_url', 'ntfy_topic', 'ntfy_token_enc')
            """,
            (owner_uid,),
        ).fetchall()
    cfg = {str(r["key"]): str(r["value"] or "") for r in rows}
    topic = cfg.get("ntfy_topic", "").strip()
    if not topic:
        return
    url = cfg.get("ntfy_url", "").strip() or DEFAULT_NTFY_URL
    token_enc = cfg.get("ntfy_token_enc", "").strip()
    token = ""
    if token_enc:
        try:
            token = decrypt_token(token_enc) or ""
        except ValueError:
            token = ""
    send_ntfy_message_async(
        url,
        topic,
        title,
        message,
        token=token,
        click_url=click_url,
        tags=tags,
    )


def list_ledger_supply_purchases(
    merchant_id: int | None, tax_year: int | None = None, tz=None
) -> list[dict]:
    """Read-only Iron Ledger supply purchases for Schedule F Tax Books."""
    if not merchant_id:
        return []
    target_tz = resolve_merchant_tz(merchant_id, tz)
    with get_connection() as conn:
        rows = conn.execute(
            """
            SELECT cl.id, cl.created_at, cl.purchase_qty, cl.purchase_unit,
                   cl.item_cost_cents, cl.shipping_cents, cl.total_cost_cents,
                   cl.vendor, cl.note,
                   c.name AS consumable_name, c.category
            FROM consumable_ledger cl
            JOIN consumables c ON c.id = cl.consumable_id
            WHERE cl.merchant_id = ?
              AND cl.reason = 'purchase'
              AND cl.total_cost_cents > 0
            ORDER BY cl.created_at DESC, cl.id DESC
            """,
            (int(merchant_id),),
        ).fetchall()
    out: list[dict] = []
    for r in rows:
        raw_ts = str(r["created_at"] or "").strip()
        try:
            local_dt = utc_to_local(raw_ts, target_tz)
            local_date = local_dt.date().isoformat()
            local_yr: int | None = local_dt.year
        except ValueError:
            local_date = raw_ts[:10]
            yr_str = local_date[:4]
            local_yr = int(yr_str) if yr_str.isdigit() and len(yr_str) == 4 else None
        if tax_year is not None and local_yr != int(tax_year):
            continue
        out.append(
            {
                "id": int(r["id"]),
                "date": local_date,
                "consumable_name": str(r["consumable_name"] or ""),
                "category": str(r["category"] or ""),
                "vendor": str(r["vendor"] or ""),
                "purchase_qty": round(float(r["purchase_qty"] or 0.0), 3),
                "purchase_unit": str(r["purchase_unit"] or ""),
                "item_cost_dollars": round(float(r["item_cost_cents"] or 0) / 100.0, 2),
                "shipping_dollars": round(float(r["shipping_cents"] or 0) / 100.0, 2),
                "total_dollars": round(float(r["total_cost_cents"] or 0) / 100.0, 2),
                "note": str(r["note"] or ""),
            }
        )
    return out


def list_ledger_completed_sales_for_tax(
    merchant_id: int | None, tax_year: int | None = None, tz=None
) -> dict:
    """Read-only completed Iron Ledger sales breakdown for unified P&L and Schedule F."""
    if not merchant_id:
        return {
            "years": [],
            "gross_product_dollars": 0.0,
            "fee_items_dollars": 0.0,
            "net_collected_dollars": 0.0,
            "sale_count": 0,
            "by_channel": {},
            "by_payment_method": {},
            "by_month": {},
            "entries": [],
        }
    target_tz = resolve_merchant_tz(merchant_id, tz)
    with get_connection() as conn:
        sale_rows = conn.execute(
            """
            SELECT id, source, external_id, occurred_at, total_cents, payment_type
            FROM sales
            WHERE merchant_id = ? AND status = 'completed'
            ORDER BY occurred_at DESC, id DESC
            """,
            (int(merchant_id),),
        ).fetchall()
        item_rows = conn.execute(
            """
            SELECT si.sale_id, si.name_snapshot, si.quantity, si.unit_price_cents,
                   COALESCE(k.item_type, 'product') AS item_type
            FROM sale_items si
            JOIN sales s ON s.id = si.sale_id
            LEFT JOIN skus k ON k.id = si.sku_id
            WHERE s.merchant_id = ? AND s.status = 'completed'
            ORDER BY si.id ASC
            """,
            (int(merchant_id),),
        ).fetchall()

    items_by_sale: dict[int, list[sqlite3.Row]] = {}
    for ir in item_rows:
        items_by_sale.setdefault(int(ir["sale_id"]), []).append(ir)

    years: set[int] = set()
    total_prod_cents = 0
    total_fee_cents = 0
    total_net_cents = 0
    sale_count = 0
    channel_cents: dict[str, int] = {}
    pm_cents: dict[str, int] = {}
    month_cents: dict[str, int] = {}
    entries: list[dict] = []

    for r in sale_rows:
        occ = str(r["occurred_at"] or "").strip()
        try:
            local_dt = utc_to_local(occ, target_tz)
            local_date = local_dt.date().isoformat()
            local_yr: int | None = local_dt.year
            ym = local_dt.strftime("%Y-%m")
        except ValueError:
            local_date = occ[:10]
            yr_str = local_date[:4]
            local_yr = int(yr_str) if yr_str.isdigit() and len(yr_str) == 4 else None
            ym = local_date[:7]

        if local_yr is not None:
            years.add(local_yr)
        if tax_year is not None and local_yr != int(tax_year):
            continue

        sid = int(r["id"])
        src = str(r["source"] or "").strip().lower()
        ext_id = str(r["external_id"] or "")
        if src == "zettle":
            channel = "Zettle POS"
        elif ext_id.startswith("shop-order-"):
            channel = "Farm Stand"
        else:
            channel = "Quick Sale"

        pm = str(r["payment_type"] or "").strip().lower() or "untagged"
        net_cents = int(r["total_cents"] or 0)
        s_items = items_by_sale.get(sid) or []
        if not s_items:
            prod_cents = net_cents
            fee_cents = 0
            item_summary = channel
        else:
            prod_cents = 0
            fee_cents = 0
            parts: list[str] = []
            for ir in s_items:
                qty_val = float(ir["quantity"] or 0)
                line_cents = int(round(qty_val * float(ir["unit_price_cents"] or 0)))
                if str(ir["item_type"] or "product").strip().lower() == "fee":
                    fee_cents += line_cents
                else:
                    prod_cents += line_cents
                qty_lbl = str(int(qty_val)) if qty_val.is_integer() else f"{qty_val:g}"
                parts.append(f"{qty_lbl}x {str(ir['name_snapshot'] or '').strip()}")
            item_summary = ", ".join(p for p in parts if p)

        total_prod_cents += prod_cents
        total_fee_cents += fee_cents
        total_net_cents += net_cents
        sale_count += 1
        channel_cents[channel] = channel_cents.get(channel, 0) + net_cents
        pm_cents[pm] = pm_cents.get(pm, 0) + net_cents
        if len(ym) == 7 and ym[4] == "-":
            month_cents[ym] = month_cents.get(ym, 0) + net_cents

        entries.append(
            {
                "sale_id": sid,
                "date": local_date,
                "channel": channel,
                "payment_method": pm,
                "item_summary": item_summary,
                "gross_dollars": round(prod_cents / 100.0, 2),
                "fee_dollars": round(fee_cents / 100.0, 2),
                "net_dollars": round(net_cents / 100.0, 2),
            }
        )

    return {
        "years": sorted(years),
        "gross_product_dollars": round(total_prod_cents / 100.0, 2),
        "fee_items_dollars": round(total_fee_cents / 100.0, 2),
        "net_collected_dollars": round(total_net_cents / 100.0, 2),
        "sale_count": sale_count,
        "by_channel": {k: round(v / 100.0, 2) for k, v in channel_cents.items()},
        "by_payment_method": {k: round(v / 100.0, 2) for k, v in pm_cents.items()},
        "by_month": {k: round(v / 100.0, 2) for k, v in sorted(month_cents.items())},
        "entries": entries,
    }


def normalize_phone_digits(raw: str | None) -> str:
    """Strip non-digits from a phone number and drop a leading US country code '1'."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return digits


def is_known_workspace_customer(
    merchant_id: int, *, phone: str = "", email: str = ""
) -> bool:
    """Return True if phone (7+ digits) or email matches a Homestead customer in this workspace."""
    if not merchant_id:
        return False
    target_email = str(email or "").strip().lower()
    check_email = bool(target_email and "@" in target_email)
    target_phone = normalize_phone_digits(phone)
    check_phone = len(target_phone) >= 7
    if not check_email and not check_phone:
        return False

    with get_connection() as conn:
        owner_uid = _get_merchant_owner_user_id(conn, int(merchant_id))
        if owner_uid is None:
            return False
        rows = conn.execute(
            "SELECT phone, email FROM customers WHERE user_id = ?",
            (owner_uid,),
        ).fetchall()

    for r in rows:
        if check_email:
            row_email = str(r["email"] or "").strip().lower()
            if row_email and row_email == target_email:
                return True
        if check_phone:
            row_phone = normalize_phone_digits(r["phone"])
            if len(row_phone) >= 7 and row_phone == target_phone:
                return True
    return False


def _normalize_farm_base_url(raw: str | None) -> str:
    """Validate an HTTP(S) base URL for Homestead links, falling back to DEFAULT_FARM_BASE_URL."""
    cleaned = str(raw or "").strip().rstrip("/")
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return DEFAULT_FARM_BASE_URL
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.netloc
        or parsed.query
        or parsed.fragment
    ):
        return DEFAULT_FARM_BASE_URL
    return cleaned


def get_farm_base_url() -> str:
    """Return the validated Homestead Planner base URL from FARM_BASE_URL (no trailing slash)."""
    return _normalize_farm_base_url(os.environ.get("FARM_BASE_URL", ""))


def _fetch_dicts(
    conn: sqlite3.Connection, sql: str, params: tuple[object, ...] = ()
) -> list[dict]:
    """Execute a read-only query and return list[dict] regardless of conn.row_factory."""
    cur = conn.execute(sql, params)
    cols = [d[0] for d in (cur.description or ())]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _project_batch_harvest_date(batch: dict) -> str:
    """Compute projected harvest date (YYYY-MM-DD) matching Homestead scheduling math."""
    start_iso = _safe_iso_date(batch.get("start_date"))
    if not start_iso:
        return ""
    start_dt = date.fromisoformat(start_iso)
    end_iso = _safe_iso_date(batch.get("end_date")) or start_iso
    end_dt = date.fromisoformat(end_iso)
    if end_dt < start_dt:
        start_dt, end_dt = end_dt, start_dt

    try:
        days_to_birth = max(0, int(batch.get("days_to_birth") or 0))
    except (TypeError, ValueError):
        days_to_birth = 0

    st_raw = batch.get("starter_weeks")
    gr_raw = batch.get("grower_weeks")
    total_weeks = 0
    if st_raw is not None or gr_raw is not None:
        try:
            total_weeks = max(0, int(st_raw or 0)) + max(0, int(gr_raw or 0))
        except (TypeError, ValueError):
            total_weeks = 0
    if total_weeks < 1:
        try:
            total_weeks = max(0, int(batch.get("weeks_to_proc") or 0))
        except (TypeError, ValueError):
            total_weeks = 0

    if days_to_birth <= 0 and total_weeks <= 0:
        return ""

    proc_base = end_dt + timedelta(days=days_to_birth) if days_to_birth > 0 else start_dt
    return (proc_base + timedelta(weeks=total_weeks)).isoformat()


def list_public_homestead_drops_for_merchant(
    conn: sqlite3.Connection,
    merchant_id: int,
    *,
    base_url: str | None = None,
) -> list[dict]:
    """List active public Homestead picking & pre-order drops owned by members of ``merchant_id``.

    Read-only cross-app bridge helper. Strictly scopes queries to ``batches`` owned by
    users in ``merchant_members`` for ``merchant_id`` and gracefully returns ``[]`` if
    Homestead tables are absent.

    When a batch has both live picking and pre-orders enabled, prefers ``picking`` while
    unclaimed harvested items exist, and falls back to ``preorder`` otherwise so each
    batch appears at most once with the best customer action.
    """
    if conn is None or not merchant_id:
        return []
    try:
        mid = int(merchant_id)
    except (TypeError, ValueError):
        return []
    if mid <= 0:
        return []

    tables = {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if "batches" not in tables or "merchant_members" not in tables:
        return []

    batch_cols = {
        str(r[1]) for r in conn.execute("PRAGMA table_info(batches)").fetchall()
    }
    if not {"id", "user_id", "name", "species", "picking_slug"}.issubset(batch_cols):
        return []

    resolved_base = (
        _normalize_farm_base_url(base_url)
        if base_url is not None
        else get_farm_base_url()
    )

    def _col(name: str, default_sql: str) -> str:
        return f"b.{name}" if name in batch_cols else f"{default_sql} AS {name}"

    select_cols = ", ".join(
        [
            "b.id",
            "b.name",
            "b.species",
            "b.picking_slug",
            _col("active", "1"),
            _col("historic_incomplete", "0"),
            _col("picking_enabled", "0"),
            _col("preorder_enabled", "0"),
            _col("preorder_cap", "NULL"),
            _col("pickup_date", "''"),
            _col("sale_unit", "'whole'"),
            _col("quantity", "0"),
            _col("start_date", "''"),
            _col("end_date", "''"),
            _col("days_to_birth", "0"),
            _col("weeks_to_proc", "0"),
            _col("starter_weeks", "NULL"),
            _col("grower_weeks", "NULL"),
        ]
    )
    where_parts = [
        "b.user_id IN (SELECT DISTINCT user_id FROM merchant_members WHERE merchant_id = ?)",
        "TRIM(COALESCE(b.picking_slug, '')) != ''",
    ]
    if "active" in batch_cols:
        where_parts.append("COALESCE(b.active, 1) = 1")
    if "historic_incomplete" in batch_cols:
        where_parts.append("COALESCE(b.historic_incomplete, 0) = 0")

    enabled_clauses: list[str] = []
    if "picking_enabled" in batch_cols:
        enabled_clauses.append("COALESCE(b.picking_enabled, 0) = 1")
    if "preorder_enabled" in batch_cols:
        enabled_clauses.append("COALESCE(b.preorder_enabled, 0) = 1")
    if not enabled_clauses:
        return []
    where_parts.append("(" + " OR ".join(enabled_clauses) + ")")

    batch_rows = _fetch_dicts(
        conn,
        f"SELECT {select_cols} FROM batches b WHERE " + " AND ".join(where_parts),
        (mid,),
    )
    if not batch_rows:
        return []

    batch_ids = [int(b["id"]) for b in batch_rows]
    marks = ",".join("?" * len(batch_ids))
    id_params = tuple(batch_ids)

    harvest_stats: dict[int, dict] = {}
    if "batch_harvests" in tables:
        bh_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(batch_harvests)").fetchall()
        }
        for_sale_expr = "COALESCE(for_sale, 1) = 1" if "for_sale" in bh_cols else "1 = 1"
        cust_null_expr = "customer_id IS NULL" if "customer_id" in bh_cols else "1 = 1"
        head_expr = "COALESCE(head_count, 1)" if "head_count" in bh_cols else "1"
        hdate_expr = "harvest_date" if "harvest_date" in bh_cols else "''"
        for r in _fetch_dicts(
            conn,
            f"""
            SELECT batch_id,
                   SUM(CASE WHEN {for_sale_expr} THEN 1 ELSE 0 END) AS total_for_sale,
                   SUM(CASE WHEN {for_sale_expr} AND {cust_null_expr} THEN 1 ELSE 0 END) AS unclaimed_count,
                   COALESCE(SUM({head_expr}), 0) AS harvested_head,
                   MIN(CASE WHEN {for_sale_expr} AND {cust_null_expr} AND {hdate_expr} != '' THEN {hdate_expr} END) AS unclaimed_harvest_date,
                   MAX(CASE WHEN {hdate_expr} != '' THEN {hdate_expr} END) AS latest_harvest_date
            FROM batch_harvests
            WHERE batch_id IN ({marks})
            GROUP BY batch_id
            """,
            id_params,
        ):
            harvest_stats[int(r["batch_id"])] = r

    share_stats: dict[int, dict] = {}
    if "harvest_shares" in tables:
        for r in _fetch_dicts(
            conn,
            f"""
            SELECT batch_id,
                   COUNT(*) AS total_shares,
                   SUM(CASE WHEN COALESCE(for_sale, 1) = 1 THEN 1 ELSE 0 END) AS total_for_sale,
                   SUM(CASE WHEN COALESCE(for_sale, 1) = 1 AND customer_id IS NULL THEN 1 ELSE 0 END) AS unclaimed_count
            FROM harvest_shares
            WHERE batch_id IN ({marks})
            GROUP BY batch_id
            """,
            id_params,
        ):
            share_stats[int(r["batch_id"])] = r

    preorder_stats: dict[int, dict] = {}
    if "batch_preorders" in tables:
        po_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(batch_preorders)").fetchall()
        }
        frac_expr = (
            "COALESCE(share_fraction, 1.0)" if "share_fraction" in po_cols else "1.0"
        )
        for r in _fetch_dicts(
            conn,
            f"""
            SELECT batch_id,
                   COALESCE(SUM(quantity), 0) AS reserved_qty,
                   COALESCE(SUM(quantity * {frac_expr}), 0.0) AS reserved_equiv
            FROM batch_preorders
            WHERE batch_id IN ({marks}) AND status = 'reserved'
            GROUP BY batch_id
            """,
            id_params,
        ):
            preorder_stats[int(r["batch_id"])] = r

    loss_totals: dict[int, int] = {}
    if "batch_losses" in tables:
        for r in _fetch_dicts(
            conn,
            f"""
            SELECT batch_id, COALESCE(SUM(count), 0) AS lost_head
            FROM batch_losses
            WHERE batch_id IN ({marks})
            GROUP BY batch_id
            """,
            id_params,
        ):
            loss_totals[int(r["batch_id"])] = max(0, int(r["lost_head"] or 0))

    live_sale_totals: dict[int, int] = {}
    if "batch_sales" in tables:
        bs_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(batch_sales)").fetchall()
        }
        if {"allocation_type", "head_count"}.issubset(bs_cols):
            for r in _fetch_dicts(
                conn,
                f"""
                SELECT batch_id, COALESCE(SUM(head_count), 0) AS live_sold_head
                FROM batch_sales
                WHERE batch_id IN ({marks}) AND allocation_type = 'Live Sale'
                GROUP BY batch_id
                """,
                id_params,
            ):
                live_sale_totals[int(r["batch_id"])] = max(
                    0, int(r["live_sold_head"] or 0)
                )

    drops: list[dict] = []
    for b in batch_rows:
        bid = int(b["id"])
        slug = str(b.get("picking_slug") or "").strip()
        if not slug:
            continue

        is_share_mode = str(b.get("sale_unit") or "whole").strip().lower() == "shares"
        picking_enabled = bool(b.get("picking_enabled"))
        preorder_enabled = bool(b.get("preorder_enabled"))

        h_info = harvest_stats.get(bid, {})
        sh_info = share_stats.get(bid, {})
        if is_share_mode and int(sh_info.get("total_shares") or 0) > 0:
            unclaimed_count = max(0, int(sh_info.get("unclaimed_count") or 0))
        else:
            unclaimed_count = max(0, int(h_info.get("unclaimed_count") or 0))

        harvested_head = max(0, int(h_info.get("harvested_head") or 0))
        quantity = max(0, int(b.get("quantity") or 0))
        lost_head = loss_totals.get(bid, 0)
        live_sold_head = live_sale_totals.get(bid, 0)
        surviving = max(0, quantity - lost_head)
        harvest_target = max(0, surviving - live_sold_head)
        is_fully_harvested = quantity > 0 and (
            harvest_target <= 0 or harvested_head >= harvest_target
        )

        # Completed batch: all target animals harvested and zero unclaimed items left.
        if is_fully_harvested and unclaimed_count == 0:
            continue

        kind: str | None = None
        available_count: int | None = None
        if picking_enabled and unclaimed_count > 0:
            kind = "picking"
            available_count = unclaimed_count
        elif preorder_enabled:
            kind = "preorder"
            raw_cap = b.get("preorder_cap")
            cap = (
                int(raw_cap)
                if raw_cap is not None and int(raw_cap) > 0
                else (harvest_target if quantity > 0 else 0)
            )
            if cap > 0:
                po_info = preorder_stats.get(bid, {})
                if is_share_mode:
                    reserved_equiv = float(po_info.get("reserved_equiv") or 0.0)
                    available_count = max(
                        0, int(math.floor(float(cap) - reserved_equiv + 1e-9))
                    )
                else:
                    reserved_qty = int(po_info.get("reserved_qty") or 0)
                    available_count = max(0, cap - reserved_qty)

        if kind is None:
            continue

        safe_slug = quote(slug, safe="-_~")
        if kind == "picking":
            path = f"/pick/{safe_slug}"
            status_label = "Live Picking"
        else:
            path = f"/reserve/{safe_slug}"
            status_label = "Pre-Orders Open"

        harvest_date = (
            _safe_iso_date(h_info.get("unclaimed_harvest_date"))
            or _safe_iso_date(h_info.get("latest_harvest_date"))
            or _project_batch_harvest_date(b)
            or ""
        )
        pickup_date = _safe_iso_date(b.get("pickup_date")) or ""

        drops.append(
            {
                "batch_id": bid,
                "name": str(b.get("name") or "").strip(),
                "species": str(b.get("species") or "").strip(),
                "kind": kind,
                "slug": slug,
                "path": path,
                "url": f"{resolved_base}{path}",
                "status_label": status_label,
                "harvest_date": harvest_date,
                "pickup_date": pickup_date,
                "available_count": available_count,
            }
        )

    def _drop_sort_key(item: dict) -> tuple[int, int, str, int]:
        kind_rank = 0 if item["kind"] == "picking" else 1
        dates = [dt for dt in (item["harvest_date"], item["pickup_date"]) if dt]
        earliest = min(dates) if dates else ""
        return (kind_rank, 1 if not earliest else 0, earliest, int(item["batch_id"]))

    drops.sort(key=_drop_sort_key)
    return drops
