"""Fire-and-forget asyncio tasks that keep a reference and log failures."""
import asyncio
import logging

log = logging.getLogger(__name__)
_running: set[asyncio.Task] = set()


def spawn(coro, name: str = "") -> asyncio.Task:
    task = asyncio.create_task(coro, name=name or None)
    _running.add(task)

    def _done(t: asyncio.Task):
        _running.discard(t)
        if not t.cancelled() and t.exception():
            log.error("Background task %s failed: %r", name or t.get_name(), t.exception())

    task.add_done_callback(_done)
    return task


async def drain(timeout: float = 5.0):
    """Wait for outstanding background tasks (used by tests and shutdown)."""
    if _running:
        await asyncio.wait(list(_running), timeout=timeout)
