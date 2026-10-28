"""system.db: the customer registry (allowlist), message dedupe and the job table."""
import json
import logging
import secrets
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from app.util import connect_sqlite, normalize_phone, now_iso

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    phone_e164 TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'blocked')),
    created_at TEXT NOT NULL,
    settings_json TEXT NOT NULL DEFAULT '{}',
    last_inbound_at TEXT,
    last_channel TEXT
);
CREATE TABLE IF NOT EXISTS processed_messages (
    provider_message_id TEXT UNIQUE NOT NULL,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, customer_id, id);
CREATE TABLE IF NOT EXISTS unknown_senders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    phone TEXT NOT NULL,
    channel TEXT NOT NULL,
    preview TEXT,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS signups (
    phone_e164 TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    step INTEGER NOT NULL DEFAULT 0,
    answers_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


@dataclass
class Customer:
    id: str
    phone_e164: str
    name: str
    status: str
    created_at: str
    settings: dict
    last_inbound_at: str | None
    last_channel: str | None

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "Customer":
        return cls(r["id"], r["phone_e164"], r["name"], r["status"], r["created_at"],
                   json.loads(r["settings_json"] or "{}"), r["last_inbound_at"], r["last_channel"])


class Registry:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.db = connect_sqlite(data_dir / "system.db")
        self.lock = threading.RLock()
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    # --- customers ---------------------------------------------------------
    def create_customer(self, phone: str, name: str) -> Customer:
        phone = normalize_phone(phone)
        with self.lock:
            existing = self.by_phone(phone, active_only=False)
            if existing:
                return existing
            cid = secrets.token_hex(6)
            self.db.execute(
                "INSERT INTO customers (id, phone_e164, name, created_at) VALUES (?, ?, ?, ?)",
                (cid, phone, name, now_iso()))
            log.info("Created customer %s (%s)", cid, name)
            return self.get(cid)

    def get(self, customer_id: str) -> Customer | None:
        r = self.db.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
        return Customer.from_row(r) if r else None

    def by_phone(self, phone: str, active_only: bool = True) -> Customer | None:
        try:
            phone = normalize_phone(phone)
        except ValueError:
            return None
        r = self.db.execute("SELECT * FROM customers WHERE phone_e164 = ?", (phone,)).fetchone()
        if not r or (active_only and r["status"] != "active"):
            return None
        return Customer.from_row(r)

    def list_customers(self, active_only: bool = True) -> list[Customer]:
        q = "SELECT * FROM customers" + (" WHERE status = 'active'" if active_only else "") + " ORDER BY created_at"
        return [Customer.from_row(r) for r in self.db.execute(q)]

    def set_status(self, customer_id: str, status: str):
        with self.lock:
            self.db.execute("UPDATE customers SET status = ? WHERE id = ?", (status, customer_id))

    def touch_inbound(self, customer_id: str, channel: str):
        with self.lock:
            self.db.execute("UPDATE customers SET last_inbound_at = ?, last_channel = ? WHERE id = ?",
                            (now_iso(), channel, customer_id))

    def update_settings(self, customer_id: str, values: dict):
        """Merge values into a customer's settings_json (their profile lives under "profile")."""
        with self.lock:
            c = self.get(customer_id)
            merged = {**(c.settings if c else {}), **values}
            self.db.execute("UPDATE customers SET settings_json = ? WHERE id = ?",
                            (json.dumps(merged, ensure_ascii=False), customer_id))

    def created_since(self, iso_time: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM customers WHERE created_at >= ?", (iso_time,)).fetchone()[0]

    # --- sign-ups in progress ------------------------------------------------------------
    def get_signup(self, phone: str) -> dict | None:
        r = self.db.execute("SELECT * FROM signups WHERE phone_e164 = ?", (normalize_phone(phone),)).fetchone()
        if not r:
            return None
        return {"phone": r["phone_e164"], "channel": r["channel"], "step": r["step"],
                "answers": json.loads(r["answers_json"]), "started_at": r["started_at"]}

    def save_signup(self, phone: str, channel: str, step: int, answers: dict):
        now = now_iso()
        with self.lock:
            self.db.execute(
                "INSERT INTO signups (phone_e164, channel, step, answers_json, started_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(phone_e164) DO UPDATE SET step = excluded.step, "
                "answers_json = excluded.answers_json, updated_at = excluded.updated_at",
                (normalize_phone(phone), channel, step, json.dumps(answers, ensure_ascii=False), now, now))

    def delete_signup(self, phone: str):
        with self.lock:
            self.db.execute("DELETE FROM signups WHERE phone_e164 = ?", (normalize_phone(phone),))

    def signups_started_since(self, iso_time: str) -> int:
        return self.db.execute("SELECT COUNT(*) FROM signups WHERE started_at >= ?", (iso_time,)).fetchone()[0]

    def log_unknown_sender(self, phone: str, channel: str, preview: str):
        with self.lock:
            self.db.execute(
                "INSERT INTO unknown_senders (phone, channel, preview, received_at) VALUES (?, ?, ?, ?)",
                (phone, channel, (preview or "")[:200], now_iso()))

    # --- dedupe ------------------------------------------------------------
    def mark_processed(self, provider_message_id: str) -> bool:
        """Returns True the first time an id is seen, False for duplicates."""
        with self.lock:
            cur = self.db.execute(
                "INSERT OR IGNORE INTO processed_messages (provider_message_id, received_at) VALUES (?, ?)",
                (provider_message_id, now_iso()))
            return cur.rowcount == 1
