"""A small loop that fires due reminders and expires old approvals, for every customer."""
import asyncio
import logging
from datetime import timedelta

from app.core import approvals
from app.util import now_iso, parse_iso, utcnow

log = logging.getLogger(__name__)

_STEP = {"daily": timedelta(days=1), "weekly": timedelta(weeks=1)}

# Consecutive delivery failures before a reminder is given up on. With the default
# 30s tick, 20 failures is about 10 minutes of an unreachable channel.
MAX_DELIVERY_FAILURES = 20


class Scheduler:
    def __init__(self, services):
        self.s = services
        self._task: asyncio.Task | None = None

    async def start(self):
        self._task = asyncio.create_task(self._loop(), name="scheduler")

    async def stop(self):
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self):
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Scheduler tick failed")
            await asyncio.sleep(self.s.settings.scheduler_interval_seconds)

    async def tick(self):
        for customer in self.s.registry.list_customers():
            ctx = self.s.context(customer)
            await self._fire_reminders(customer, ctx)
            await self._expire_approvals(customer, ctx)

    async def _fire_reminders(self, customer, ctx):
        due = ctx.db.all("SELECT * FROM reminders WHERE status = 'active' AND due_at <= ?", (now_iso(),))
        for r in due:
            # Deliver first, update state only on success: a failed send retries on the
            # next tick instead of silently losing the reminder.
            try:
                delivered = await self.s.runtime.notify(customer, f"⏰ Reminder: {r['text']}")
            except Exception:
                log.exception("Could not deliver reminder %s", r["id"])
                delivered = False
            if delivered:
                log.info("Fired reminder %s for %s", r["id"], customer.id)
                if r["recurrence"] in _STEP:
                    nxt = parse_iso(r["due_at"])
                    while nxt <= utcnow():
                        nxt += _STEP[r["recurrence"]]
                    ctx.db.execute("UPDATE reminders SET due_at = ?, failures = 0 WHERE id = ?",
                                   (nxt.isoformat(timespec="seconds"), r["id"]))
                else:
                    ctx.db.execute("UPDATE reminders SET status = 'done' WHERE id = ?", (r["id"],))
                continue
            failures = (r["failures"] or 0) + 1
            if failures >= MAX_DELIVERY_FAILURES:
                ctx.db.execute("UPDATE reminders SET status = 'failed', failures = ? WHERE id = ?",
                               (failures, r["id"]))
                log.error("Reminder %s given up after %d failed deliveries: %s",
                          r["id"], failures, r["text"][:80])
            else:
                ctx.db.execute("UPDATE reminders SET failures = ? WHERE id = ?", (failures, r["id"]))
                log.warning("Reminder %s delivery failed (%d/%d); will retry",
                            r["id"], failures, MAX_DELIVERY_FAILURES)

    async def _expire_approvals(self, customer, ctx):
        for row in approvals.expire_due(ctx, self.s.settings.approval_timeout_minutes):
            await self.s.runtime.agent.cancel_for_approval(ctx, row, "expired")
            try:
                await self.s.runtime.notify(customer, f"⌛ Approval expired, so I did NOT do this:\n{row['preview_text']}")
            except Exception:
                log.exception("Could not send expiry notice")
