"""Durable job queue in system.db plus an asyncio worker pool.

- Jobs survive restarts: anything left 'running' after a crash is re-queued on start.
- One customer's jobs run strictly in order, one at a time; different customers run in parallel.
"""
import asyncio
import json
import logging
from typing import Awaitable, Callable

from app.customers.registry import Registry
from app.util import now_iso

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3

Handler = Callable[[dict], Awaitable[None]]
FailureHandler = Callable[[dict, str], Awaitable[None]]


class JobQueue:
    def __init__(self, registry: Registry, handler: Handler, on_failure: FailureHandler | None = None,
                 workers: int = 4):
        self.registry = registry
        self.handler = handler
        self.on_failure = on_failure
        self.worker_count = workers
        self._wake = asyncio.Event()
        self._claim_lock = asyncio.Lock()
        self._workers: list[asyncio.Task] = []
        self._stopping = False
        self.last_job_at: str | None = None

    @property
    def db(self):
        return self.registry.db

    def enqueue(self, customer_id: str, kind: str, payload: dict) -> int:
        with self.registry.lock:
            now = now_iso()
            job_id = self.db.execute(
                "INSERT INTO jobs (customer_id, kind, payload_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (customer_id, kind, json.dumps(payload), now, now)).lastrowid
        self._wake.set()
        return job_id

    def update_payload(self, job_id: int, payload: dict):
        with self.registry.lock:
            self.db.execute("UPDATE jobs SET payload_json = ?, updated_at = ? WHERE id = ?",
                            (json.dumps(payload), now_iso(), job_id))

    def absorb_followups(self, job: dict) -> list[dict]:
        """Take over plain text messages from the same customer that queued up behind `job`
        (stopping at anything that isn't one), mark them done, and return their payloads."""
        absorbed = []
        with self.registry.lock:
            rows = self.db.execute(
                "SELECT * FROM jobs WHERE customer_id = ? AND status = 'queued' AND id > ? ORDER BY id",
                (job["customer_id"], job["id"])).fetchall()
            for r in rows:
                pl = json.loads(r["payload_json"])
                if (r["kind"] != "message" or pl.get("task_id") or pl.get("button_id")
                        or (pl.get("text") or "").strip().startswith("/") or pl.get("channel") != job["payload"].get("channel")):
                    break
                self.db.execute("UPDATE jobs SET status = 'done', error = ?, updated_at = ? WHERE id = ?",
                                (f"merged into job {job['id']}", now_iso(), r["id"]))
                absorbed.append(pl)
        return absorbed

    def depth(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')").fetchone()[0]

    def recover(self) -> list[dict]:
        """Re-queue jobs that were running when the app died. Returns the ones given up on."""
        given_up = []
        with self.registry.lock:
            rows = self.db.execute("SELECT * FROM jobs WHERE status = 'running'").fetchall()
            for r in rows:
                if r["attempts"] >= MAX_ATTEMPTS:
                    self.db.execute("UPDATE jobs SET status = 'failed', error = ?, updated_at = ? WHERE id = ?",
                                    ("Gave up after repeated crashes", now_iso(), r["id"]))
                    given_up.append(_row_to_job(r))
                else:
                    self.db.execute("UPDATE jobs SET status = 'queued', updated_at = ? WHERE id = ?",
                                    (now_iso(), r["id"]))
                    log.warning("Recovered job %s (attempt %s) after restart", r["id"], r["attempts"])
        return given_up

    async def start(self):
        self._stopping = False
        for job in self.recover():
            if self.on_failure:
                await self.on_failure(job, "The app restarted several times while working on this, so I stopped.")
        self._workers = [asyncio.create_task(self._worker(i), name=f"worker-{i}")
                         for i in range(self.worker_count)]

    async def stop(self):
        self._stopping = True
        self._wake.set()
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []

    def _claim(self) -> dict | None:
        with self.registry.lock:
            r = self.db.execute("""
                SELECT * FROM jobs j
                WHERE j.status = 'queued'
                  AND NOT EXISTS (SELECT 1 FROM jobs r WHERE r.customer_id = j.customer_id AND r.status = 'running')
                ORDER BY j.id LIMIT 1""").fetchone()
            if not r:
                return None
            self.db.execute(
                "UPDATE jobs SET status = 'running', attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (now_iso(), r["id"]))
            job = _row_to_job(r)
            job["attempts"] += 1
            return job

    def _finish(self, job_id: int, status: str, error: str | None = None):
        with self.registry.lock:
            self.db.execute("UPDATE jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                            (status, error, now_iso(), job_id))
        self.last_job_at = now_iso()
        self._wake.set()  # another job for this customer may now be claimable

    async def _worker(self, n: int):
        while not self._stopping:
            async with self._claim_lock:
                job = self._claim()
            if job is None:
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.handler(job)
                self._finish(job["id"], "done")
            except asyncio.CancelledError:
                raise  # leave as 'running'; recovered on next start
            except Exception as e:
                log.exception("Job %s failed", job["id"])
                self._finish(job["id"], "failed", repr(e)[:500])
                if self.on_failure:
                    try:
                        await self.on_failure(job, "Sorry, something went wrong while working on that.")
                    except Exception:
                        log.exception("on_failure handler failed")

    async def run_until_idle(self, timeout: float = 10.0):
        """Test helper: wait until no jobs are queued or running."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while self.depth() and loop.time() < end:
            await asyncio.sleep(0.05)


def _row_to_job(r) -> dict:
    return {"id": r["id"], "customer_id": r["customer_id"], "kind": r["kind"],
            "payload": json.loads(r["payload_json"]), "attempts": r["attempts"]}
