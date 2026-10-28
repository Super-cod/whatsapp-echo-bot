"""Pending approvals for high-risk actions."""
import json
from datetime import timedelta

from app.customers.store import CustomerContext
from app.util import now_iso, parse_iso, utcnow


def create(ctx: CustomerContext, task_id: int, action: str, args: dict, preview: str) -> int:
    return ctx.db.insert(
        "INSERT INTO approvals (task_id, action_name, args_json, preview_text, created_at) VALUES (?, ?, ?, ?, ?)",
        (task_id, action, json.dumps(args, ensure_ascii=False), preview, now_iso()))


def get(ctx: CustomerContext, approval_id: int):
    return ctx.db.one("SELECT * FROM approvals WHERE id = ?", (approval_id,))


def resolve(ctx: CustomerContext, approval_id: int, approved: bool) -> bool:
    """Mark a pending approval approved/rejected. False if it wasn't pending anymore."""
    cur = ctx.db.execute(
        "UPDATE approvals SET status = ?, resolved_at = ? WHERE id = ? AND status = 'pending'",
        ("approved" if approved else "rejected", now_iso(), approval_id))
    return cur.rowcount == 1


def is_expired(row, timeout_minutes: int) -> bool:
    return utcnow() - parse_iso(row["created_at"]) > timedelta(minutes=timeout_minutes)


def expire_due(ctx: CustomerContext, timeout_minutes: int) -> list:
    """Expire pending approvals older than the timeout; return the rows that expired."""
    cutoff = (utcnow() - timedelta(minutes=timeout_minutes)).isoformat(timespec="seconds")
    rows = ctx.db.all("SELECT * FROM approvals WHERE status = 'pending' AND created_at < ?", (cutoff,))
    expired = []
    for r in rows:
        cur = ctx.db.execute("UPDATE approvals SET status = 'expired', resolved_at = ? "
                             "WHERE id = ? AND status = 'pending'", (now_iso(), r["id"]))
        if cur.rowcount:
            expired.append(r)
    return expired


def approval_text(preview: str, timeout_minutes: int) -> str:
    return f"🔐 Approve this action?\n\n{preview}\n\n(Expires in {timeout_minutes} min.)"


def buttons(approval_id: int) -> list[tuple[str, str]]:
    return [(f"appr:{approval_id}:yes", "Yes"), (f"appr:{approval_id}:no", "No")]
