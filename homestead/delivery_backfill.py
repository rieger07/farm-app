"""Dry-run preview and atomic backfill to consolidate standalone delivery fee lines."""

from __future__ import annotations

import re
from typing import Any

from homestead.db.core import get_db_connection
from homestead.receipt_allocation import allocate_signed_total

_DELIVERY_FEE_RE = re.compile(
    r"\b("
    r"delivery(?:\s+fee|\s+charge|\s+tip|\s+service)?"
    r"|shipping(?:\s+fee|\s+charge|\s*&\s*handling)?"
    r"|freight(?:\s+fee|\s+charge)?"
    r"|fuel\s+surcharge"
    r"|driver\s+tip"
    r"|handling\s+fee"
    r"|pallet\s+fee"
    r")\b",
    re.IGNORECASE,
)


def is_delivery_fee_note(notes: str | None) -> bool:
    """Return True if an expense note looks like a standalone delivery/shipping fee."""
    txt = str(notes or "").strip()
    if not txt:
        return False
    return bool(_DELIVERY_FEE_RE.search(txt))


def _load_target_rows_for_group(
    conn, uid: int, group_id: str, exclude_expense_ids: set[int]
) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []

    for r in conn.execute(
        """
        SELECT fl.id, fl.cost_total AS amount, COALESCE(fl.delivery_fee, 0.0) AS delivery_fee,
               fl.feed_type, b.name AS batch_name
        FROM batch_feed_logs fl
        JOIN batches b ON b.id = fl.batch_id
        WHERE b.user_id = ? AND fl.receipt_group_id = ? AND fl.cost_total > 0
        ORDER BY fl.id ASC
        """,
        (uid, group_id),
    ).fetchall():
        targets.append(
            {
                "table": "batch_feed_logs",
                "id": int(r["id"]),
                "label": f"Batch Feed · {r['batch_name']} ({r['feed_type']})",
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    for r in conn.execute(
        """
        SELECT id, cost_total AS amount, COALESCE(delivery_fee, 0.0) AS delivery_fee,
               feed_type
        FROM layer_feed_logs
        WHERE user_id = ? AND receipt_group_id = ? AND cost_total > 0
        ORDER BY id ASC
        """,
        (uid, group_id),
    ).fetchall():
        targets.append(
            {
                "table": "layer_feed_logs",
                "id": int(r["id"]),
                "label": f"Layer Feed ({r['feed_type']})",
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    for r in conn.execute(
        """
        SELECT fl.id, fl.cost_total AS amount, COALESCE(fl.delivery_fee, 0.0) AS delivery_fee,
               fl.feed_category, h.name AS herd_name
        FROM herd_feed_logs fl
        JOIN herds h ON h.id = fl.herd_id
        WHERE fl.user_id = ? AND fl.receipt_group_id = ? AND fl.cost_total > 0
        ORDER BY fl.id ASC
        """,
        (uid, group_id),
    ).fetchall():
        targets.append(
            {
                "table": "herd_feed_logs",
                "id": int(r["id"]),
                "label": f"Herd Feed · {r['herd_name']} ({r['feed_category']})",
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    for r in conn.execute(
        """
        SELECT id, category, amount, COALESCE(delivery_fee, 0.0) AS delivery_fee, notes
        FROM farm_expenses
        WHERE user_id = ? AND receipt_group_id = ? AND amount > 0
        ORDER BY id ASC
        """,
        (uid, group_id),
    ).fetchall():
        eid = int(r["id"])
        if eid in exclude_expense_ids:
            continue
        lbl = str(r["category"] or "Other")
        if r["notes"]:
            lbl = f"{lbl} ({str(r['notes'])[:36]})"
        targets.append(
            {
                "table": "farm_expenses",
                "id": eid,
                "label": lbl,
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    return targets


def _load_target_rows_for_date_vendor(
    conn, uid: int, dt: str, vendor_lower: str, exclude_expense_ids: set[int]
) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []

    for r in conn.execute(
        """
        SELECT fl.id, fl.cost_total AS amount, COALESCE(fl.delivery_fee, 0.0) AS delivery_fee,
               fl.feed_type, b.name AS batch_name
        FROM batch_feed_logs fl
        JOIN batches b ON b.id = fl.batch_id
        WHERE b.user_id = ? AND fl.feed_date = ? AND LOWER(TRIM(COALESCE(fl.vendor, ''))) = ?
          AND fl.cost_total > 0
        ORDER BY fl.id ASC
        """,
        (uid, dt, vendor_lower),
    ).fetchall():
        targets.append(
            {
                "table": "batch_feed_logs",
                "id": int(r["id"]),
                "label": f"Batch Feed · {r['batch_name']} ({r['feed_type']})",
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    for r in conn.execute(
        """
        SELECT id, cost_total AS amount, COALESCE(delivery_fee, 0.0) AS delivery_fee,
               feed_type
        FROM layer_feed_logs
        WHERE user_id = ? AND feed_date = ? AND LOWER(TRIM(COALESCE(vendor, ''))) = ?
          AND cost_total > 0
        ORDER BY id ASC
        """,
        (uid, dt, vendor_lower),
    ).fetchall():
        targets.append(
            {
                "table": "layer_feed_logs",
                "id": int(r["id"]),
                "label": f"Layer Feed ({r['feed_type']})",
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    for r in conn.execute(
        """
        SELECT fl.id, fl.cost_total AS amount, COALESCE(fl.delivery_fee, 0.0) AS delivery_fee,
               fl.feed_category, h.name AS herd_name
        FROM herd_feed_logs fl
        JOIN herds h ON h.id = fl.herd_id
        WHERE fl.user_id = ? AND fl.feed_date = ? AND LOWER(TRIM(COALESCE(fl.vendor, ''))) = ?
          AND fl.cost_total > 0
        ORDER BY fl.id ASC
        """,
        (uid, dt, vendor_lower),
    ).fetchall():
        targets.append(
            {
                "table": "herd_feed_logs",
                "id": int(r["id"]),
                "label": f"Herd Feed · {r['herd_name']} ({r['feed_category']})",
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    for r in conn.execute(
        """
        SELECT id, category, amount, COALESCE(delivery_fee, 0.0) AS delivery_fee, notes
        FROM farm_expenses
        WHERE user_id = ? AND expense_date = ? AND LOWER(TRIM(COALESCE(vendor, ''))) = ?
          AND amount > 0
        ORDER BY id ASC
        """,
        (uid, dt, vendor_lower),
    ).fetchall():
        eid = int(r["id"])
        if eid in exclude_expense_ids:
            continue
        lbl = str(r["category"] or "Other")
        if r["notes"]:
            lbl = f"{lbl} ({str(r['notes'])[:36]})"
        targets.append(
            {
                "table": "farm_expenses",
                "id": eid,
                "label": lbl,
                "amount": round(float(r["amount"] or 0.0), 2),
                "delivery_fee": round(float(r["delivery_fee"] or 0.0), 2),
            }
        )

    return targets


def _attach_proration_preview(
    targets: list[dict[str, Any]], total_fee: float
) -> list[dict[str, Any]]:
    weights = [float(t["amount"]) for t in targets]
    shares = allocate_signed_total(total_fee, weights, decimals=2)
    out: list[dict[str, Any]] = []
    for t, sh in zip(targets, shares):
        out.append(
            {
                **t,
                "added_fee": sh,
                "new_amount": round(float(t["amount"]) + sh, 2),
                "new_delivery_fee": round(float(t["delivery_fee"]) + sh, 2),
            }
        )
    return out


def find_delivery_fee_backfill_candidates(user_id: int) -> list[dict[str, Any]]:
    """Find standalone delivery-fee expense lines that can be prorated onto sibling receipt lines."""
    uid = int(user_id)
    with get_db_connection() as conn:
        rows = conn.execute(
            """
            SELECT id, expense_date, vendor, category, amount,
                   COALESCE(delivery_fee, 0.0) AS delivery_fee,
                   notes, COALESCE(receipt_group_id, '') AS receipt_group_id
            FROM farm_expenses
            WHERE user_id = ? AND amount > 0 AND COALESCE(delivery_fee, 0.0) = 0.0
            ORDER BY expense_date DESC, id DESC
            """,
            (uid,),
        ).fetchall()

        fee_rows = [dict(r) for r in rows if is_delivery_fee_note(r["notes"])]
        if not fee_rows:
            return []

        all_fee_ids = {int(r["id"]) for r in fee_rows}

        # Group fee rows by receipt_group_id when grouped, else by (date, vendor_lower)
        grouped_buckets: dict[str, list[dict[str, Any]]] = {}
        ungrouped_buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for r in fee_rows:
            gid = str(r["receipt_group_id"] or "").strip()
            if gid:
                grouped_buckets.setdefault(gid, []).append(r)
            else:
                dt = str(r["expense_date"] or "")[:10]
                v_low = str(r["vendor"] or "").strip().lower()
                if dt and v_low:
                    ungrouped_buckets.setdefault((dt, v_low), []).append(r)

        candidates: list[dict[str, Any]] = []

        for gid, f_list in grouped_buckets.items():
            targets = _load_target_rows_for_group(conn, uid, gid, all_fee_ids)
            if not targets:
                continue
            total_fee = round(sum(float(f["amount"]) for f in f_list), 2)
            prorated = _attach_proration_preview(targets, total_fee)
            candidates.append(
                {
                    "candidate_key": f"group:{gid}",
                    "match_type": "split_group",
                    "match_label": "Split receipt",
                    "date": str(f_list[0]["expense_date"] or "")[:10],
                    "vendor": str(f_list[0]["vendor"] or "").strip(),
                    "receipt_group_id": gid,
                    "fee_expense_ids": [int(f["id"]) for f in f_list],
                    "fee_lines": [
                        {
                            "id": int(f["id"]),
                            "category": str(f["category"] or "Other"),
                            "amount": round(float(f["amount"]), 2),
                            "notes": str(f["notes"] or "").strip(),
                        }
                        for f in f_list
                    ],
                    "total_fee": total_fee,
                    "targets": prorated,
                }
            )

        for (dt, v_low), f_list in ungrouped_buckets.items():
            targets = _load_target_rows_for_date_vendor(conn, uid, dt, v_low, all_fee_ids)
            if not targets:
                continue
            total_fee = round(sum(float(f["amount"]) for f in f_list), 2)
            prorated = _attach_proration_preview(targets, total_fee)
            candidates.append(
                {
                    "candidate_key": f"dv:{dt}:{v_low}",
                    "match_type": "same_day_vendor",
                    "match_label": "Same date & vendor",
                    "date": dt,
                    "vendor": str(f_list[0]["vendor"] or "").strip(),
                    "receipt_group_id": "",
                    "fee_expense_ids": [int(f["id"]) for f in f_list],
                    "fee_lines": [
                        {
                            "id": int(f["id"]),
                            "category": str(f["category"] or "Other"),
                            "amount": round(float(f["amount"]), 2),
                            "notes": str(f["notes"] or "").strip(),
                        }
                        for f in f_list
                    ],
                    "total_fee": total_fee,
                    "targets": prorated,
                }
            )

    candidates.sort(key=lambda c: (c["date"], c["vendor"].lower()), reverse=True)
    return candidates


def apply_delivery_fee_backfill(
    user_id: int, selected_keys: list[str]
) -> tuple[int, float]:
    """Atomically prorate selected delivery-fee expense lines onto their matched receipt lines."""
    uid = int(user_id)
    key_set = {str(k or "").strip() for k in selected_keys if str(k or "").strip()}
    if not key_set:
        return 0, 0.0

    candidates = [
        c for c in find_delivery_fee_backfill_candidates(uid) if c["candidate_key"] in key_set
    ]
    if not candidates:
        return 0, 0.0

    consolidated_count = 0
    total_fee_consolidated = 0.0

    with get_db_connection() as conn:
        for cand in candidates:
            fee_ids = cand["fee_expense_ids"]
            # Re-verify fee rows exist and belong to user
            placeholders = ",".join("?" for _ in fee_ids)
            live_fees = conn.execute(
                f"SELECT id, amount FROM farm_expenses WHERE user_id = ? AND id IN ({placeholders})",
                (uid, *fee_ids),
            ).fetchall()
            if len(live_fees) != len(fee_ids):
                continue

            for t in cand["targets"]:
                tbl = t["table"]
                tid = int(t["id"])
                add_fee = round(float(t["added_fee"]), 2)
                if add_fee == 0.0:
                    continue
                if tbl == "batch_feed_logs":
                    conn.execute(
                        """
                        UPDATE batch_feed_logs
                        SET cost_total = ROUND(cost_total + ?, 2),
                            delivery_fee = ROUND(COALESCE(delivery_fee, 0.0) + ?, 2)
                        WHERE id = ?
                          AND batch_id IN (SELECT id FROM batches WHERE user_id = ?)
                        """,
                        (add_fee, add_fee, tid, uid),
                    )
                elif tbl == "layer_feed_logs":
                    conn.execute(
                        """
                        UPDATE layer_feed_logs
                        SET cost_total = ROUND(cost_total + ?, 2),
                            delivery_fee = ROUND(COALESCE(delivery_fee, 0.0) + ?, 2)
                        WHERE id = ? AND user_id = ?
                        """,
                        (add_fee, add_fee, tid, uid),
                    )
                elif tbl == "herd_feed_logs":
                    conn.execute(
                        """
                        UPDATE herd_feed_logs
                        SET cost_total = ROUND(cost_total + ?, 2),
                            delivery_fee = ROUND(COALESCE(delivery_fee, 0.0) + ?, 2)
                        WHERE id = ? AND user_id = ?
                        """,
                        (add_fee, add_fee, tid, uid),
                    )
                elif tbl == "farm_expenses":
                    conn.execute(
                        """
                        UPDATE farm_expenses
                        SET amount = ROUND(amount + ?, 2),
                            delivery_fee = ROUND(COALESCE(delivery_fee, 0.0) + ?, 2)
                        WHERE id = ? AND user_id = ?
                        """,
                        (add_fee, add_fee, tid, uid),
                    )

            conn.execute(
                f"DELETE FROM farm_expenses WHERE user_id = ? AND id IN ({placeholders})",
                (uid, *fee_ids),
            )
            consolidated_count += 1
            total_fee_consolidated = round(total_fee_consolidated + float(cand["total_fee"]), 2)

        conn.commit()

    return consolidated_count, total_fee_consolidated
