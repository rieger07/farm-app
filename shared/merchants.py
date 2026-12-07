"""Shared workspaces (merchants), membership roles, invites, and payment handles."""

from __future__ import annotations

from datetime import datetime, timedelta
import secrets
import sqlite3
from zoneinfo import ZoneInfo

from shared.db import get_connection
from shared.tz import (
    default_timezone_name,
    has_request_tz,
    normalize_timezone,
    resolve_tz,
    safe_timezone_name,
)

OWNER, MANAGER, STAFF = "owner", "manager", "staff"
ROLES = (OWNER, MANAGER, STAFF)
STOCK_MODES = ("restock", "set", "adjust")
DEFAULT_STOCK_MODE = "restock"


def _now() -> str:
    return datetime.utcnow().isoformat(timespec="seconds")


def clean_payment_handle(raw: str, kind: str) -> str:
    """Normalize a Venmo username or PayPal.Me handle (strips @ and URL prefixes)."""
    val = str(raw or "").strip()
    if not val:
        return ""
    low = val.lower()
    if kind == "venmo":
        for prefix in (
            "https://venmo.com/u/",
            "http://venmo.com/u/",
            "https://www.venmo.com/u/",
            "https://venmo.com/",
            "http://venmo.com/",
            "https://www.venmo.com/",
            "venmo.com/u/",
            "venmo.com/",
        ):
            if low.startswith(prefix):
                val = val[len(prefix) :]
                break
    elif kind == "paypal":
        for prefix in (
            "https://www.paypal.me/",
            "http://www.paypal.me/",
            "https://paypal.me/",
            "http://paypal.me/",
            "www.paypal.me/",
            "paypal.me/",
        ):
            if low.startswith(prefix):
                val = val[len(prefix) :]
                break
    val = val.split("?", 1)[0].split("#", 1)[0].strip().strip("/").lstrip("@")
    if "/" in val:
        val = val.split("/", 1)[0]
    return val[:64]


def count_merchants() -> int:
    """Return total number of merchant/farm workspaces."""
    conn = get_connection()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM merchants").fetchone()[0])
    finally:
        conn.close()


def create_merchant(
    name: str, owner_user_id: int | None = None, timezone: str | None = None
) -> int:
    """Create a merchant workspace and optionally assign an owner member."""
    clean = str(name or "").strip()[:120]
    if not clean:
        raise ValueError("Merchant name cannot be empty.")
    tz_clean = safe_timezone_name(timezone)
    conn = get_connection()
    try:
        now_iso = _now()
        cur = conn.execute(
            "INSERT INTO merchants (name, timezone, created_at) VALUES (?, ?, ?)",
            (clean, tz_clean, now_iso),
        )
        merchant_id = int(cur.lastrowid)
        if owner_user_id is not None:
            conn.execute(
                "INSERT INTO merchant_members (merchant_id, user_id, role, created_at)"
                " VALUES (?, ?, ?, ?)",
                (merchant_id, int(owner_user_id), OWNER, now_iso),
            )
        conn.commit()
        return merchant_id
    finally:
        conn.close()


def rename_merchant(merchant_id: int, new_name: str) -> None:
    """Rename a merchant/farm workspace."""
    clean = str(new_name or "").strip()[:120]
    if not clean:
        raise ValueError("Merchant name cannot be empty.")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE merchants SET name = ? WHERE id = ?",
            (clean, int(merchant_id)),
        )
        conn.commit()
    finally:
        conn.close()


def delete_merchant(merchant_id: int) -> None:
    """Delete a merchant workspace."""
    conn = get_connection()
    try:
        conn.execute("DELETE FROM merchants WHERE id = ?", (int(merchant_id),))
        conn.commit()
    finally:
        conn.close()


def get_payment_handles(merchant_id: int) -> dict[str, str]:
    """Return normalized stored Venmo and PayPal handles for a merchant."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT venmo_handle, paypal_handle FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        if not row:
            return {"venmo_handle": "", "paypal_handle": ""}
        return {
            "venmo_handle": (row["venmo_handle"] or "").strip(),
            "paypal_handle": (row["paypal_handle"] or "").strip(),
        }
    finally:
        conn.close()


def update_payment_handles(
    merchant_id: int, venmo_handle: str = "", paypal_handle: str = ""
) -> dict[str, str]:
    """Clean and persist Venmo and PayPal handles for a merchant."""
    venmo = clean_payment_handle(venmo_handle, "venmo")
    paypal = clean_payment_handle(paypal_handle, "paypal")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE merchants SET venmo_handle = ?, paypal_handle = ? WHERE id = ?",
            (venmo, paypal, int(merchant_id)),
        )
        conn.commit()
        return {"venmo_handle": venmo, "paypal_handle": paypal}
    finally:
        conn.close()


def get_default_stock_mode(merchant_id: int) -> str:
    """Return the workspace's default Inventory stock update action."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT default_stock_mode FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        val = (row["default_stock_mode"] or "").strip() if row else ""
        return val if val in STOCK_MODES else DEFAULT_STOCK_MODE
    finally:
        conn.close()


def update_default_stock_mode(merchant_id: int, mode: str) -> str:
    """Validate and persist the workspace's default Inventory stock update action."""
    clean = str(mode or "").strip().lower()
    if clean not in STOCK_MODES:
        raise ValueError("Invalid default stock action.")
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE merchants SET default_stock_mode = ? WHERE id = ?",
            (clean, int(merchant_id)),
        )
        conn.commit()
        return clean
    finally:
        conn.close()


def get_cogs_enabled(merchant_id: int) -> bool:
    """Return True if opt-in Product Costs & Supplies (COGS) is enabled for a merchant."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT cogs_enabled FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        return bool(row and int(row["cogs_enabled"] or 0))
    finally:
        conn.close()


def update_cogs_enabled(merchant_id: int, enabled: bool) -> bool:
    """Persist opt-in Product Costs & Supplies (COGS) flag for a merchant."""
    val = 1 if enabled else 0
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE merchants SET cogs_enabled = ? WHERE id = ?",
            (val, int(merchant_id)),
        )
        conn.commit()
        return bool(val)
    finally:
        conn.close()


def get_merchant_timezone(merchant_id: int) -> str:
    """Return the validated IANA timezone configured for a merchant workspace."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT timezone FROM merchants WHERE id = ?",
            (int(merchant_id),),
        ).fetchone()
        return safe_timezone_name(row["timezone"] if row else None)
    finally:
        conn.close()


def update_merchant_timezone(merchant_id: int, tz_name: str) -> str:
    """Validate and persist an IANA timezone for a merchant workspace."""
    clean = normalize_timezone(tz_name)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE merchants SET timezone = ? WHERE id = ?",
            (clean, int(merchant_id)),
        )
        conn.commit()
        return clean
    finally:
        conn.close()


def resolve_merchant_tz(merchant_id: int | None, tz=None) -> ZoneInfo:
    """Resolve an explicit tz, active request tz, or a workspace's stored timezone."""
    if tz is not None:
        return resolve_tz(tz)
    if has_request_tz():
        return resolve_tz()
    if merchant_id:
        return ZoneInfo(get_merchant_timezone(int(merchant_id)))
    return resolve_tz()


def list_user_merchants(user_id: int, is_admin: bool = False) -> list[dict]:
    """Return merchants available in the workspace switcher for a user."""
    conn = get_connection()
    try:
        if is_admin:
            rows = conn.execute(
                """
                SELECT mr.id AS merchant_id, mr.name AS merchant_name,
                       mr.timezone AS timezone,
                       COALESCE(m.role, 'owner') AS role
                FROM merchants mr
                LEFT JOIN merchant_members m
                  ON m.merchant_id = mr.id AND m.user_id = ?
                ORDER BY mr.id ASC
                """,
                (int(user_id),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT m.merchant_id, mr.name AS merchant_name,
                       mr.timezone AS timezone, m.role
                FROM merchant_members m
                JOIN merchants mr ON mr.id = m.merchant_id
                WHERE m.user_id = ?
                ORDER BY m.merchant_id ASC
                """,
                (int(user_id),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["timezone"] = safe_timezone_name(d.get("timezone"))
            out.append(d)
        return out
    finally:
        conn.close()


def get_merchant_primary_owner_user_id(
    merchant_id: int,
    fallback_user_id: int,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Return the primary owner's user_id for a merchant workspace."""
    owns_conn = conn is None
    c = conn if conn is not None else get_connection()
    try:
        row = c.execute(
            """
            SELECT user_id FROM merchant_members
            WHERE merchant_id = ?
            ORDER BY CASE role WHEN 'owner' THEN 0 WHEN 'manager' THEN 1 ELSE 2 END,
                     created_at ASC, user_id ASC
            LIMIT 1
            """,
            (int(merchant_id),),
        ).fetchone()
        return int(row["user_id"]) if row else int(fallback_user_id)
    finally:
        if owns_conn:
            c.close()


def add_member(merchant_id: int, user_id: int, role: str) -> None:
    """Add or update a user's membership role in a workspace."""
    if role not in ROLES:
        raise ValueError(f"Unknown role: {role}")
    conn = get_connection()
    try:
        conn.execute(
            "INSERT INTO merchant_members (merchant_id, user_id, role, created_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(merchant_id, user_id) DO UPDATE SET role = excluded.role",
            (int(merchant_id), int(user_id), role, _now()),
        )
        conn.commit()
    finally:
        conn.close()


def update_member_role(
    merchant_id: int, user_id: int, role: str, allow_zero_owners: bool = False
) -> None:
    """Change an existing workspace member's role, guarding the last owner unless allowed."""
    if role not in ROLES:
        raise ValueError(f"Unknown role: {role}")
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT role FROM merchant_members WHERE merchant_id = ? AND user_id = ?",
            (int(merchant_id), int(user_id)),
        ).fetchone()
        if not row:
            raise ValueError("Member not found in this workspace.")
        if row["role"] == OWNER and role != OWNER and not allow_zero_owners:
            owners = conn.execute(
                "SELECT COUNT(*) FROM merchant_members"
                " WHERE merchant_id = ? AND role = ?",
                (int(merchant_id), OWNER),
            ).fetchone()[0]
            if owners <= 1:
                raise ValueError("Cannot demote the last owner.")
        conn.execute(
            "UPDATE merchant_members SET role = ? WHERE merchant_id = ? AND user_id = ?",
            (role, int(merchant_id), int(user_id)),
        )
        conn.commit()
    finally:
        conn.close()


def remove_member(
    merchant_id: int, user_id: int, allow_zero_owners: bool = False
) -> None:
    """Remove a member. The last owner cannot be removed unless allow_zero_owners=True."""
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT role FROM merchant_members WHERE merchant_id = ? AND user_id = ?",
            (int(merchant_id), int(user_id)),
        ).fetchone()
        if not row:
            return
        if row["role"] == OWNER and not allow_zero_owners:
            owners = conn.execute(
                "SELECT COUNT(*) FROM merchant_members"
                " WHERE merchant_id = ? AND role = ?",
                (int(merchant_id), OWNER),
            ).fetchone()[0]
            if owners <= 1:
                raise ValueError("Cannot remove the last owner.")
        conn.execute(
            "DELETE FROM merchant_members WHERE merchant_id = ? AND user_id = ?",
            (int(merchant_id), int(user_id)),
        )
        conn.commit()
    finally:
        conn.close()


def get_membership(
    user_id: int, merchant_id: int | None = None, is_admin: bool = False
) -> dict | None:
    """Return the user's membership (or synthesized owner access for platform admins)."""
    conn = get_connection()
    try:
        if merchant_id is not None:
            row = conn.execute(
                "SELECT m.merchant_id, m.role, mr.name AS merchant_name, mr.timezone AS timezone"
                " FROM merchant_members m JOIN merchants mr ON mr.id = m.merchant_id"
                " WHERE m.user_id = ? AND m.merchant_id = ?",
                (int(user_id), int(merchant_id)),
            ).fetchone()
            if row:
                d = dict(row)
                d["timezone"] = safe_timezone_name(d.get("timezone"))
                return d
            if is_admin:
                mr = conn.execute(
                    "SELECT id AS merchant_id, name AS merchant_name, timezone FROM merchants WHERE id = ?",
                    (int(merchant_id),),
                ).fetchone()
                if mr:
                    return {
                        "merchant_id": int(mr["merchant_id"]),
                        "merchant_name": mr["merchant_name"],
                        "timezone": safe_timezone_name(mr["timezone"]),
                        "role": OWNER,
                    }

        row = conn.execute(
            "SELECT m.merchant_id, m.role, mr.name AS merchant_name, mr.timezone AS timezone"
            " FROM merchant_members m JOIN merchants mr ON mr.id = m.merchant_id"
            " WHERE m.user_id = ? ORDER BY m.merchant_id LIMIT 1",
            (int(user_id),),
        ).fetchone()
        if row:
            d = dict(row)
            d["timezone"] = safe_timezone_name(d.get("timezone"))
            return d
        if is_admin:
            mr = conn.execute(
                "SELECT id AS merchant_id, name AS merchant_name, timezone FROM merchants ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if mr:
                return {
                    "merchant_id": int(mr["merchant_id"]),
                    "merchant_name": mr["merchant_name"],
                    "timezone": safe_timezone_name(mr["timezone"]),
                    "role": OWNER,
                }
        return None
    finally:
        conn.close()


def list_members(merchant_id: int) -> list[dict]:
    """List workspace members ordered by role privilege then join time."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT m.merchant_id, m.user_id, u.username,
                   COALESCE(NULLIF(u.display_name, ''), u.username) AS display_name,
                   u.is_admin, m.role, m.created_at
            FROM merchant_members m
            JOIN users u ON u.id = m.user_id
            WHERE m.merchant_id = ?
            ORDER BY CASE m.role WHEN 'owner' THEN 0 WHEN 'manager' THEN 1 ELSE 2 END,
                     m.created_at ASC, u.id ASC
            """,
            (int(merchant_id),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def list_all_users_with_memberships() -> list[dict]:
    """List every user in the shared DB along with their merchant memberships."""
    conn = get_connection()
    try:
        users = conn.execute(
            "SELECT id, username, display_name, is_admin, created_at FROM users ORDER BY id ASC"
        ).fetchall()
        members = conn.execute(
            """
            SELECT m.user_id, m.merchant_id, m.role, mr.name AS merchant_name
            FROM merchant_members m
            JOIN merchants mr ON mr.id = m.merchant_id
            ORDER BY m.merchant_id ASC
            """
        ).fetchall()
        by_user: dict[int, list[dict]] = {}
        for m in members:
            by_user.setdefault(int(m["user_id"]), []).append(dict(m))
        out = []
        for u in users:
            d = dict(u)
            d["is_admin"] = bool(d["is_admin"])
            d["memberships"] = by_user.get(int(d["id"]), [])
            out.append(d)
        return out
    finally:
        conn.close()


# ---- One-time onboarding invites ------------------------------------------


def create_invite(
    merchant_id: int | None = None,
    role: str = OWNER,
    default_merchant_name: str = "",
    note: str = "",
    created_by: int | None = None,
    days_valid: int = 14,
) -> str:
    """Create a one-time workspace invite token."""
    if role not in ROLES:
        raise ValueError(f"Unknown role: {role}")
    if merchant_id is None and role != OWNER:
        role = OWNER  # new merchant invites always create an owner
    token = secrets.token_urlsafe(20)
    now = datetime.utcnow()
    expires = now + timedelta(days=max(1, int(days_valid)))
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO merchant_invites
            (token, merchant_id, default_merchant_name, role, note, created_by, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                token,
                int(merchant_id) if merchant_id is not None else None,
                default_merchant_name.strip(),
                role,
                note.strip(),
                int(created_by) if created_by is not None else None,
                expires.isoformat(timespec="seconds"),
                now.isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
        return token
    finally:
        conn.close()


def get_invite(token: str) -> dict | None:
    """Fetch invite details and validity status."""
    if not token:
        return None
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT i.*, mr.name AS merchant_name
            FROM merchant_invites i
            LEFT JOIN merchants mr ON mr.id = i.merchant_id
            WHERE i.token = ?
            """,
            (str(token).strip(),),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        now_iso = _now()
        d["expired"] = bool(d["expires_at"] and d["expires_at"] < now_iso)
        d["redeemed"] = bool(d["used_at"])
        d["valid"] = not d["expired"] and not d["redeemed"]
        return d
    finally:
        conn.close()


def redeem_invite(
    token: str, user_id: int, merchant_name: str = "", timezone: str = ""
) -> int:
    """Redeem a valid invite for user_id. Returns the merchant_id joined or created."""
    inv = get_invite(token)
    if not inv or not inv["valid"]:
        raise ValueError("This invite link is expired or has already been used.")
    now_iso = _now()
    if inv["merchant_id"] is not None:
        mid = int(inv["merchant_id"])
        add_member(mid, int(user_id), inv["role"])
    else:
        chosen_name = (
            merchant_name.strip()
            or inv["default_merchant_name"]
            or "My Business"
        )
        mid = create_merchant(chosen_name, int(user_id), timezone=timezone)
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE merchant_invites SET used_at = ?, used_by = ? WHERE token = ?",
            (now_iso, int(user_id), str(token).strip()),
        )
        conn.commit()
    finally:
        conn.close()
    return mid


def list_invites() -> list[dict]:
    """List all workspace invites newest-first."""
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT i.*, mr.name AS merchant_name, u.username AS used_by_username
            FROM merchant_invites i
            LEFT JOIN merchants mr ON mr.id = i.merchant_id
            LEFT JOIN users u ON u.id = i.used_by
            ORDER BY i.created_at DESC
            """
        ).fetchall()
        now_iso = _now()
        out = []
        for r in rows:
            d = dict(r)
            d["expired"] = bool(d["expires_at"] and d["expires_at"] < now_iso)
            d["redeemed"] = bool(d["used_at"])
            out.append(d)
        return out
    finally:
        conn.close()


def delete_invite(token: str) -> None:
    """Delete an invite token."""
    conn = get_connection()
    try:
        conn.execute("DELETE FROM merchant_invites WHERE token = ?", (str(token).strip(),))
        conn.commit()
    finally:
        conn.close()
