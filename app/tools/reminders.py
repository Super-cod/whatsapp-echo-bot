"""Reminders. The scheduler (core/scheduler.py) fires them and messages the customer."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.tools.base import Tool
from app.util import parse_iso, utcnow


def _fmt_local(due_utc: str, tz: str) -> str:
    return parse_iso(due_utc).astimezone(ZoneInfo(tz)).strftime("%a %d %b %H:%M")


class SetReminder(Tool):
    name = "set_reminder"
    description = ("Set a reminder that will be messaged to the user later. Give either in_minutes "
                   "(relative) or at (local date-time, ISO format like 2026-10-28T18:30).")
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "What to remind about"},
            "in_minutes": {"type": "number", "description": "Minutes from now"},
            "at": {"type": "string", "description": "Local date-time, ISO 8601, e.g. 2026-10-28T18:30"},
            "recurrence": {"type": "string", "enum": ["none", "daily", "weekly"], "default": "none"},
        },
        "required": ["text"],
    }
    risk = "low"

    async def run(self, ctx, text, in_minutes=None, at=None, recurrence="none"):
        tz = ZoneInfo(ctx.timezone)
        if in_minutes is not None:
            due = utcnow() + timedelta(minutes=float(in_minutes))
        elif at:
            local = datetime.fromisoformat(at)
            local = local if local.tzinfo else local.replace(tzinfo=tz)
            due = local.astimezone(timezone.utc)
        else:
            return "Error: give in_minutes or at."
        if due < utcnow() - timedelta(minutes=1):
            return f"Error: that time ({due.astimezone(tz):%d %b %H:%M}) is in the past."
        rec = None if recurrence in (None, "", "none") else recurrence
        rid = ctx.db.insert("INSERT INTO reminders (text, due_at, recurrence) VALUES (?, ?, ?)",
                            (text, due.isoformat(timespec="seconds"), rec))
        when = _fmt_local(due.isoformat(), ctx.timezone)
        return f"Reminder #{rid} set for {when} ({ctx.timezone}){', repeats ' + rec if rec else ''}: {text}"

    def notice(self, args):
        return f"Reminder saved: {args.get('text', '')}"


class ListReminders(Tool):
    name = "list_reminders"
    description = "List the user's active reminders."
    risk = "read"

    async def run(self, ctx):
        rows = ctx.db.all("SELECT * FROM reminders WHERE status = 'active' ORDER BY due_at")
        if not rows:
            return "No active reminders."
        return "\n".join(f"#{r['id']} {_fmt_local(r['due_at'], ctx.timezone)}"
                         f"{' (' + r['recurrence'] + ')' if r['recurrence'] else ''}: {r['text']}" for r in rows)


class CancelReminder(Tool):
    name = "cancel_reminder"
    description = "Cancel an active reminder by its id (get ids from list_reminders)."
    parameters = {"type": "object", "properties": {"reminder_id": {"type": "integer"}}, "required": ["reminder_id"]}
    risk = "low"

    async def run(self, ctx, reminder_id):
        cur = ctx.db.execute("UPDATE reminders SET status = 'cancelled' WHERE id = ? AND status = 'active'",
                             (int(reminder_id),))
        return f"Reminder #{reminder_id} cancelled." if cur.rowcount else f"No active reminder #{reminder_id}."

    def notice(self, args):
        return f"Reminder #{args.get('reminder_id')} cancelled"
