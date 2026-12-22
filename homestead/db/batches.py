"""Livestock batches, mortality losses, harvests, sales, feed logs, and milestones."""

from datetime import datetime
import secrets

from homestead.config import LIFECYCLE_TYPES, infer_lifecycle_type
from homestead.db.core import (
    _resolve_user_id,
    get_db_connection,
    get_species_defaults,
)
from homestead.db.shares import (
    backfill_batch_harvest_shares,
    normalize_paid_date,
    normalize_sale_unit,
)
from homestead.db.herds import resolve_batch_lineage
from shared.bridge import normalize_homestead_payment_method
from shared.tz import local_today_iso


def _opt_pos_int(val: object) -> int | None:
    if val is None or val == "":
        return None
    try:
        iv = int(val)
        return iv if iv > 0 else None
    except (TypeError, ValueError):
        return None


def list_batches(user_id: int | None = None) -> list[dict]:
    uid = _resolve_user_id(user_id)
    with get_db_connection() as conn:
        if uid is not None:
            rows = conn.execute(
                "SELECT * FROM batches WHERE user_id = ? ORDER BY start_date ASC, id ASC",
                (uid,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM batches ORDER BY start_date ASC, id ASC"
            ).fetchall()
        return [dict(r) for r in rows]


def list_batch_losses(
    batch_id: int | None = None, user_id: int | None = None
) -> list[dict]:
    uid = _resolve_user_id(user_id)
    with get_db_connection() as conn:
        if batch_id is not None:
            rows = conn.execute(
                "SELECT * FROM batch_losses WHERE batch_id = ? ORDER BY loss_date ASC, id ASC",
                (int(batch_id),),
            ).fetchall()
        elif uid is not None:
            rows = conn.execute(
                """
                SELECT bl.* FROM batch_losses bl
                JOIN batches b ON b.id = bl.batch_id
                WHERE b.user_id = ?
                ORDER BY bl.loss_date ASC, bl.id ASC
                """,
                (uid,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM batch_losses ORDER BY loss_date ASC, id ASC"
            ).fetchall()
        return [dict(r) for r in rows]


def add_batch_loss(
    batch_id: int, loss_date: str, count: int, reason: str = ""
) -> int:
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO batch_losses (batch_id, loss_date, count, reason, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                int(batch_id),
                str(loss_date),
                max(1, int(count)),
                str(reason).strip(),
                datetime.utcnow().isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def delete_batch_loss(loss_id: int) -> None:
    with get_db_connection() as conn:
        conn.execute("DELETE FROM batch_losses WHERE id = ?", (int(loss_id),))
        conn.commit()


def list_batch_harvests(
    batch_id: int | None = None, user_id: int | None = None
) -> list[dict]:
    uid = _resolve_user_id(user_id)
    with get_db_connection() as conn:
        if batch_id is not None:
            rows = conn.execute(
                "SELECT * FROM batch_harvests WHERE batch_id = ? ORDER BY harvest_date ASC, id ASC",
                (int(batch_id),),
            ).fetchall()
        elif uid is not None:
            rows = conn.execute(
                """
                SELECT bh.* FROM batch_harvests bh
                JOIN batches b ON b.id = bh.batch_id
                WHERE b.user_id = ?
                ORDER BY bh.harvest_date ASC, bh.id ASC
                """,
                (uid,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM batch_harvests ORDER BY harvest_date ASC, id ASC"
            ).fetchall()
        return [dict(r) for r in rows]


def add_batch_harvest(
    batch_id: int,
    harvest_date: str,
    head_count: int,
    dressed_lbs: float,
    processing_cost_total: float,
    notes: str = "",
    receipt_url: str = "",
    drive_file_id: str = "",
    for_sale: bool = True,
) -> int:
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO batch_harvests (
                batch_id, harvest_date, head_count, dressed_lbs, processing_cost_total,
                notes, receipt_url, drive_file_id, for_sale, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(batch_id),
                str(harvest_date),
                max(1, int(head_count)),
                max(0.0, float(dressed_lbs)),
                max(0.0, float(processing_cost_total)),
                str(notes).strip(),
                str(receipt_url or "").strip(),
                str(drive_file_id or "").strip(),
                1 if for_sale else 0,
                datetime.utcnow().isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def delete_batch_harvest(harvest_id: int) -> None:
    with get_db_connection() as conn:
        conn.execute(
            "DELETE FROM harvest_shares WHERE harvest_id = ?", (int(harvest_id),)
        )
        conn.execute(
            "DELETE FROM batch_harvests WHERE id = ?", (int(harvest_id),)
        )
        conn.commit()


def list_batch_sales(
    batch_id: int | None = None, user_id: int | None = None
) -> list[dict]:
    uid = _resolve_user_id(user_id)
    with get_db_connection() as conn:
        if batch_id is not None:
            rows = conn.execute(
                "SELECT * FROM batch_sales WHERE batch_id = ? ORDER BY entry_date ASC, id ASC",
                (int(batch_id),),
            ).fetchall()
        elif uid is not None:
            rows = conn.execute(
                """
                SELECT bs.* FROM batch_sales bs
                JOIN batches b ON b.id = bs.batch_id
                WHERE b.user_id = ?
                ORDER BY bs.entry_date ASC, bs.id ASC
                """,
                (uid,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM batch_sales ORDER BY entry_date ASC, id ASC"
            ).fetchall()
        return [dict(r) for r in rows]


def add_batch_sale(
    batch_id: int,
    entry_date: str,
    allocation_type: str,
    weight_lbs: float = 0.0,
    revenue: float = 0.0,
    notes: str = "",
    payment_method: str = "",
    head_count: int = 0,
    customer_id: int | None = None,
) -> int:
    raw_alloc = str(allocation_type or "").lower()
    if "live" in raw_alloc:
        resolved_type = "Live Sale"
        wt = round(max(0.0, float(weight_lbs or 0.0)), 2)
        hc = max(1, int(head_count or 1))
        cid = int(customer_id) if customer_id else None
        rev = max(0.0, float(revenue or 0.0))
        pm = normalize_homestead_payment_method(payment_method)
    elif "freezer" in raw_alloc:
        resolved_type = "Home Freezer"
        wt = max(0.01, float(weight_lbs))
        hc = 0
        cid = None
        rev = 0.0
        pm = ""
    else:
        resolved_type = "Customer Sale"
        wt = max(0.01, float(weight_lbs))
        hc = 0
        cid = int(customer_id) if customer_id else None
        rev = max(0.0, float(revenue or 0.0))
        pm = normalize_homestead_payment_method(payment_method)
    with get_db_connection() as conn:
        cursor = conn.execute(
            """
            INSERT INTO batch_sales (
                batch_id, entry_date, allocation_type, weight_lbs, revenue,
                payment_method, head_count, customer_id, notes, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(batch_id),
                str(entry_date),
                resolved_type,
                wt,
                rev,
                pm,
                hc,
                cid,
                str(notes).strip(),
                datetime.utcnow().isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def update_batch_sale_details(
    batch_id: int,
    sale_id: int,
    payment_method: str,
    entry_date: str | None = None,
) -> bool:
    """Update payment_method and optional entry_date on a Customer Sale or Live Sale row."""
    pm = normalize_homestead_payment_method(payment_method)
    clean_date = normalize_paid_date(entry_date)
    set_sql = "payment_method = ?"
    params: list[object] = [pm]
    if clean_date:
        set_sql += ", entry_date = ?"
        params.append(clean_date)
    params.extend([int(sale_id), int(batch_id)])
    with get_db_connection() as conn:
        cur = conn.execute(
            f"""
            UPDATE batch_sales
            SET {set_sql}
            WHERE id = ? AND batch_id = ? AND allocation_type IN ('Customer Sale', 'Live Sale')
            """,
            params,
        )
        conn.commit()
        return cur.rowcount > 0


def update_batch_sale_payment_method(
    batch_id: int, sale_id: int, payment_method: str
) -> bool:
    """Update payment_method on a batch Customer Sale row."""
    return update_batch_sale_details(batch_id, sale_id, payment_method)


def delete_batch_sale(sale_id: int) -> None:
    with get_db_connection() as conn:
        conn.execute("DELETE FROM batch_sales WHERE id = ?", (int(sale_id),))
        conn.commit()


def list_batch_feed_logs(batch_id: int) -> list[dict]:
    with get_db_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM batch_feed_logs WHERE batch_id = ? ORDER BY feed_date DESC, id DESC",
            (int(batch_id),),
        ).fetchall()
        return [dict(r) for r in rows]


def add_batch_feed_log(
    batch_id: int,
    feed_date: str,
    feed_type: str,
    bags: float,
    feed_lbs: float,
    cost_total: float,
    notes: str = "",
    receipt_url: str = "",
    drive_file_id: str = "",
    vendor: str = "",
    receipt_group_id: str = "",
    delivery_fee: float = 0.0,
) -> int:
    ft = "starter" if str(feed_type).strip().lower() == "starter" else "grower"
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            INSERT INTO batch_feed_logs (
                batch_id, feed_date, feed_type, bags, feed_lbs, cost_total,
                delivery_fee, notes, receipt_url, drive_file_id, vendor,
                receipt_group_id, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(batch_id),
                str(feed_date),
                ft,
                round(float(bags), 2),
                round(float(feed_lbs), 2),
                round(float(cost_total), 2),
                round(float(delivery_fee or 0.0), 2),
                str(notes or "").strip(),
                str(receipt_url or "").strip(),
                str(drive_file_id or "").strip(),
                str(vendor or "").strip(),
                str(receipt_group_id or "").strip(),
                datetime.utcnow().isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return int(cur.lastrowid)


def attach_batch_feed_receipt(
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
            UPDATE batch_feed_logs
            SET receipt_url = ?,
                drive_file_id = COALESCE(NULLIF(?, ''), drive_file_id)
            WHERE id = ?
              AND batch_id IN (SELECT id FROM batches WHERE user_id = ?)
            """,
            (clean_url, str(drive_file_id or "").strip(), int(log_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def attach_batch_harvest_receipt(
    harvest_id: int,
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
            UPDATE batch_harvests
            SET receipt_url = ?,
                drive_file_id = COALESCE(NULLIF(?, ''), drive_file_id)
            WHERE id = ?
              AND batch_id IN (SELECT id FROM batches WHERE user_id = ?)
            """,
            (clean_url, str(drive_file_id or "").strip(), int(harvest_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def delete_batch_feed_log(log_id: int) -> None:
    with get_db_connection() as conn:
        conn.execute("DELETE FROM batch_feed_logs WHERE id = ?", (int(log_id),))
        conn.commit()


def delete_batch_feed_log_for_user(log_id: int, user_id: int) -> bool:
    with get_db_connection() as conn:
        cur = conn.execute(
            """
            DELETE FROM batch_feed_logs
            WHERE id = ?
              AND batch_id IN (SELECT id FROM batches WHERE user_id = ?)
            """,
            (int(log_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def set_batch_actual_feed(
    batch_id: int,
    actual_feed_lbs: float | None,
    actual_feed_cost: float | None,
) -> None:
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE batches SET actual_feed_lbs = ?, actual_feed_cost = ? WHERE id = ?",
            (
                float(actual_feed_lbs) if actual_feed_lbs is not None else None,
                float(actual_feed_cost) if actual_feed_cost is not None else None,
                int(batch_id),
            ),
        )
        conn.commit()


def _normalize_batch_payload(
    batch_data: dict, user_id: int | None = None
) -> dict:
    species = str(batch_data.get("species", "chicken chicks")).strip().lower()
    defaults = get_species_defaults(species, user_id=user_id)

    has_phased = (
        "starter_weeks" in batch_data
        or "grower_weeks" in batch_data
        or "starter_feed_lbs" in batch_data
        or "grower_feed_lbs" in batch_data
    )

    if has_phased:
        starter_weeks = min(
            520,
            max(
                0,
                int(batch_data.get("starter_weeks", defaults["starter_weeks"])),
            ),
        )
        grower_weeks = min(
            520,
            max(
                0,
                int(batch_data.get("grower_weeks", defaults["grower_weeks"])),
            ),
        )
        if starter_weeks + grower_weeks < 1:
            grower_weeks = 1
        starter_feed_lbs = max(
            0.0,
            float(
                batch_data.get("starter_feed_lbs", defaults["starter_feed_lbs"])
            ),
        )
        grower_feed_lbs = max(
            0.0,
            float(
                batch_data.get("grower_feed_lbs", defaults["grower_feed_lbs"])
            ),
        )
        weeks_to_proc = starter_weeks + grower_weeks
        feed_total = round(starter_feed_lbs + grower_feed_lbs, 4)
    else:
        weeks_to_proc = min(
            1040,
            max(
                1,
                int(batch_data.get("weeks_to_proc", defaults["weeks_to_proc"])),
            ),
        )
        feed_total = max(
            0.0, float(batch_data.get("feed_total", defaults["feed_total"]))
        )
        default_wks = max(
            1, defaults["starter_weeks"] + defaults["grower_weeks"]
        )
        default_fd = max(
            0.001, defaults["starter_feed_lbs"] + defaults["grower_feed_lbs"]
        )
        starter_weeks = min(
            520,
            min(
                weeks_to_proc,
                max(
                    0,
                    round(
                        weeks_to_proc
                        * (defaults["starter_weeks"] / default_wks)
                    ),
                ),
            ),
        )
        grower_weeks = min(520, max(0, weeks_to_proc - starter_weeks))
        starter_feed_lbs = round(
            feed_total * (defaults["starter_feed_lbs"] / default_fd), 2
        )
        grower_feed_lbs = round(max(0.0, feed_total - starter_feed_lbs), 2)

    start_str = str(batch_data.get("start_date", local_today_iso()))
    end_str = str(batch_data.get("end_date", start_str))
    days_to_birth = min(
        3650,
        max(0, int(batch_data.get("days_to_birth", defaults["days_to_birth"]))),
    )
    lc_type = str(
        batch_data.get("lifecycle_type")
        or defaults.get("lifecycle_type")
        or infer_lifecycle_type(species, days_to_birth)
    )
    if lc_type not in LIFECYCLE_TYPES:
        lc_type = infer_lifecycle_type(species, days_to_birth)

    return {
        "name": str(batch_data.get("name") or f"{species.title()} Batch"),
        "species": species,
        "lifecycle_type": lc_type,
        "quantity": max(1, int(batch_data.get("quantity", 1))),
        "start_date": start_str,
        "end_date": end_str,
        "days_to_birth": days_to_birth,
        "weeks_to_proc": weeks_to_proc,
        "feed_total": feed_total,
        "starter_weeks": starter_weeks,
        "starter_feed_lbs": starter_feed_lbs,
        "grower_weeks": grower_weeks,
        "grower_feed_lbs": grower_feed_lbs,
        "starter_bag_price": max(
            0.0,
            float(
                batch_data.get(
                    "starter_bag_price", defaults["starter_bag_price"]
                )
            ),
        ),
        "grower_bag_price": max(
            0.0,
            float(
                batch_data.get("grower_bag_price", defaults["grower_bag_price"])
            ),
        ),
        "unit_cost": max(
            0.0, float(batch_data.get("unit_cost", defaults["unit_cost"]))
        ),
        "processing_cost": max(
            0.0,
            float(
                batch_data.get("processing_cost", defaults["processing_cost"])
            ),
        ),
        "expected_yield_lbs": max(
            0.0,
            float(
                batch_data.get(
                    "expected_yield_lbs", defaults["expected_yield_lbs"]
                )
            ),
        ),
        "sale_price_per_lb": max(
            0.0,
            float(
                batch_data.get(
                    "sale_price_per_lb", defaults["sale_price_per_lb"]
                )
            ),
        ),
        "sale_unit": normalize_sale_unit(batch_data.get("sale_unit"))
        if "sale_unit" in batch_data
        else None,
        "customer_pays_butcher": (
            1 if batch_data.get("customer_pays_butcher") else 0
        )
        if "customer_pays_butcher" in batch_data
        else None,
        "active": (1 if batch_data.get("active", True) else 0)
        if "active" in batch_data
        else None,
        "historic_incomplete": (1 if batch_data.get("historic_incomplete") else 0)
        if "historic_incomplete" in batch_data
        else None,
        "has_source_herd": "source_herd_id" in batch_data,
        "source_herd_id": _opt_pos_int(batch_data.get("source_herd_id")),
        "has_dam": "dam_animal_id" in batch_data,
        "dam_animal_id": _opt_pos_int(batch_data.get("dam_animal_id")),
        "has_sire": "sire_animal_id" in batch_data,
        "sire_animal_id": _opt_pos_int(batch_data.get("sire_animal_id")),
        "notes": str(batch_data.get("notes", "")),
    }


def save_batch(
    batch_data: dict,
    batch_id: int | None = None,
    user_id: int | None = None,
) -> int:
    uid = _resolve_user_id(user_id)
    norm = _normalize_batch_payload(batch_data, user_id=uid)
    has_lineage = norm["has_source_herd"] or norm["has_dam"] or norm["has_sire"]
    with get_db_connection() as conn:
        if batch_id is not None:
            if has_lineage and uid is not None:
                cur_row = conn.execute(
                    "SELECT source_herd_id, dam_animal_id, sire_animal_id FROM batches WHERE id = ? AND user_id = ?",
                    (int(batch_id), uid),
                ).fetchone()
                raw_hid = norm["source_herd_id"] if norm["has_source_herd"] else (cur_row["source_herd_id"] if cur_row else None)
                if norm["has_source_herd"] and norm["source_herd_id"] is None:
                    raw_dam = norm["dam_animal_id"] if norm["has_dam"] else None
                    raw_sire = norm["sire_animal_id"] if norm["has_sire"] else None
                else:
                    raw_dam = norm["dam_animal_id"] if norm["has_dam"] else (cur_row["dam_animal_id"] if cur_row else None)
                    raw_sire = norm["sire_animal_id"] if norm["has_sire"] else (cur_row["sire_animal_id"] if cur_row else None)
                val_hid, val_dam, val_sire = resolve_batch_lineage(
                    uid, raw_hid, raw_dam, raw_sire, conn=conn
                )
            else:
                val_hid = val_dam = val_sire = None

            set_clauses = [
                "name = ?",
                "species = ?",
                "lifecycle_type = ?",
                "quantity = ?",
                "start_date = ?",
                "end_date = ?",
                "days_to_birth = ?",
                "weeks_to_proc = ?",
                "feed_total = ?",
                "starter_weeks = ?",
                "starter_feed_lbs = ?",
                "grower_weeks = ?",
                "grower_feed_lbs = ?",
                "starter_bag_price = ?",
                "grower_bag_price = ?",
                "unit_cost = ?",
                "processing_cost = ?",
                "expected_yield_lbs = ?",
                "sale_price_per_lb = ?",
                "notes = ?",
            ]
            params: list[object] = [
                norm["name"],
                norm["species"],
                norm["lifecycle_type"],
                norm["quantity"],
                norm["start_date"],
                norm["end_date"],
                norm["days_to_birth"],
                norm["weeks_to_proc"],
                norm["feed_total"],
                norm["starter_weeks"],
                norm["starter_feed_lbs"],
                norm["grower_weeks"],
                norm["grower_feed_lbs"],
                norm["starter_bag_price"],
                norm["grower_bag_price"],
                norm["unit_cost"],
                norm["processing_cost"],
                norm["expected_yield_lbs"],
                norm["sale_price_per_lb"],
                norm["notes"],
            ]
            if norm["active"] is not None:
                set_clauses.append("active = ?")
                params.append(norm["active"])
            if norm["historic_incomplete"] is not None:
                set_clauses.append("historic_incomplete = ?")
                params.append(norm["historic_incomplete"])
            if norm["sale_unit"] is not None:
                set_clauses.append("sale_unit = ?")
                params.append(norm["sale_unit"])
            if norm["customer_pays_butcher"] is not None:
                set_clauses.append("customer_pays_butcher = ?")
                params.append(norm["customer_pays_butcher"])
            if has_lineage and uid is not None:
                set_clauses.extend(["source_herd_id = ?", "dam_animal_id = ?", "sire_animal_id = ?"])
                params.extend([val_hid, val_dam, val_sire])
            params.append(int(batch_id))
            conn.execute(
                f"UPDATE batches SET {', '.join(set_clauses)} WHERE id = ?",
                params,
            )
            if norm["sale_unit"] == "shares":
                backfill_batch_harvest_shares(int(batch_id), conn=conn)
            conn.commit()
            return int(batch_id)
        else:
            s_unit = norm["sale_unit"] or "whole"
            cust_butcher = int(norm["customer_pays_butcher"] or 0)
            active_val = 1 if norm["active"] is None else norm["active"]
            incomplete_val = int(norm["historic_incomplete"] or 0)
            if has_lineage and uid is not None:
                val_hid, val_dam, val_sire = resolve_batch_lineage(
                    uid, norm["source_herd_id"], norm["dam_animal_id"], norm["sire_animal_id"], conn=conn
                )
            else:
                val_hid, val_dam, val_sire = norm["source_herd_id"], norm["dam_animal_id"], norm["sire_animal_id"]
            cursor = conn.execute(
                """
                INSERT INTO batches (
                    user_id, name, species, lifecycle_type, quantity, start_date, end_date,
                    days_to_birth, weeks_to_proc, feed_total,
                    starter_weeks, starter_feed_lbs, grower_weeks, grower_feed_lbs,
                    starter_bag_price, grower_bag_price, unit_cost,
                    processing_cost, expected_yield_lbs, sale_price_per_lb,
                    sale_unit, customer_pays_butcher, active, historic_incomplete,
                    source_herd_id, dam_animal_id, sire_animal_id, notes,
                    picking_slug, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    norm["name"],
                    norm["species"],
                    norm["lifecycle_type"],
                    norm["quantity"],
                    norm["start_date"],
                    norm["end_date"],
                    norm["days_to_birth"],
                    norm["weeks_to_proc"],
                    norm["feed_total"],
                    norm["starter_weeks"],
                    norm["starter_feed_lbs"],
                    norm["grower_weeks"],
                    norm["grower_feed_lbs"],
                    norm["starter_bag_price"],
                    norm["grower_bag_price"],
                    norm["unit_cost"],
                    norm["processing_cost"],
                    norm["expected_yield_lbs"],
                    norm["sale_price_per_lb"],
                    s_unit,
                    cust_butcher,
                    active_val,
                    incomplete_val,
                    val_hid,
                    val_dam,
                    val_sire,
                    norm["notes"],
                    secrets.token_urlsafe(10),
                    datetime.utcnow().isoformat(timespec="seconds"),
                ),
            )
            conn.commit()
            return int(cursor.lastrowid)


def set_batch_active(batch_id: int, active: bool) -> None:
    with get_db_connection() as conn:
        conn.execute(
            "UPDATE batches SET active = ? WHERE id = ?",
            (1 if active else 0, int(batch_id)),
        )
        conn.commit()


def list_acknowledged_milestones(batch_ids: list[int]) -> set[tuple[int, str]]:
    if not batch_ids:
        return set()
    marks = ",".join("?" * len(batch_ids))
    with get_db_connection() as conn:
        rows = conn.execute(
            f"SELECT batch_id, task FROM batch_milestones_ack WHERE batch_id IN ({marks})",
            [int(b) for b in batch_ids],
        ).fetchall()
    return {(int(r["batch_id"]), str(r["task"])) for r in rows}


def acknowledge_milestone(batch_id: int, task: str, done: bool = True) -> None:
    with get_db_connection() as conn:
        if done:
            conn.execute(
                """
                INSERT INTO batch_milestones_ack (batch_id, task, done_at)
                VALUES (?, ?, ?)
                ON CONFLICT(batch_id, task) DO UPDATE SET done_at = excluded.done_at
                """,
                (int(batch_id), str(task), datetime.utcnow().isoformat(timespec="seconds")),
            )
        else:
            conn.execute(
                "DELETE FROM batch_milestones_ack WHERE batch_id = ? AND task = ?",
                (int(batch_id), str(task)),
            )
        conn.commit()


def delete_batch(batch_id: int) -> None:
    with get_db_connection() as conn:
        conn.execute(
            "DELETE FROM animal_health_events WHERE batch_id = ?", (int(batch_id),)
        )
        conn.execute(
            "UPDATE herd_animals SET source_batch_id = NULL WHERE source_batch_id = ?",
            (int(batch_id),),
        )
        conn.execute(
            "DELETE FROM harvest_shares WHERE batch_id = ?", (int(batch_id),)
        )
        conn.execute(
            "DELETE FROM batch_sales WHERE batch_id = ?", (int(batch_id),)
        )
        conn.execute(
            "DELETE FROM batch_harvests WHERE batch_id = ?", (int(batch_id),)
        )
        conn.execute(
            "DELETE FROM batch_losses WHERE batch_id = ?", (int(batch_id),)
        )
        conn.execute("DELETE FROM batches WHERE id = ?", (int(batch_id),))
        conn.commit()
