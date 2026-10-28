"""Per-customer storage. Every customer gets their own folder and SQLite file.

All per-customer DB access goes through `get_db(customer_id)` / `CustomerContext`.
Nothing in here can open two customers' data at once.
"""
import logging
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from pathlib import Path

from app.util import connect_sqlite

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_ID_RE = re.compile(r"^[a-z0-9]{6,32}$")


class CustomerDB:
    """A thin, thread-safe wrapper around one customer's agent.db."""

    def __init__(self, path: Path):
        self.path = path
        self.conn = connect_sqlite(path)
        self.lock = threading.RLock()

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def insert(self, sql: str, params: tuple | dict = ()) -> int:
        with self.lock:
            return self.conn.execute(sql, params).lastrowid

    def close(self):
        with self.lock:
            self.conn.close()


@dataclass
class CustomerContext:
    """Everything a tool or the agent may touch for one customer. Nothing global."""
    customer_id: str
    name: str
    phone: str
    root: Path
    db: CustomerDB
    files_dir: Path
    browser_profile_dir: Path
    logs_dir: Path
    timezone: str = "UTC"
    services: object | None = None  # app.services.Services, set by the runtime
    task_id: int | None = None
    extra: dict = field(default_factory=dict)

    def safe_path(self, relative: str) -> Path:
        """Resolve a path inside this customer's files dir; refuse anything outside it."""
        p = (self.files_dir / relative).resolve()
        if not p.is_relative_to(self.files_dir.resolve()):
            raise PermissionError(f"Path escapes customer folder: {relative}")
        return p


class Store:
    def __init__(self, data_dir: Path):
        self.base = (data_dir / "customers").resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self._dbs: dict[str, CustomerDB] = {}
        self._lock = threading.Lock()

    def customer_root(self, customer_id: str) -> Path:
        if not _ID_RE.match(customer_id or ""):
            raise ValueError(f"Invalid customer id: {customer_id!r}")
        root = (self.base / customer_id).resolve()
        if root.parent != self.base:
            raise ValueError("Customer path escapes data dir")
        return root

    def ensure_customer(self, customer_id: str) -> Path:
        root = self.customer_root(customer_id)
        for sub in ("files", "browser_profile", "logs"):
            (root / sub).mkdir(parents=True, exist_ok=True)
        self.get_db(customer_id)
        return root

    def get_db(self, customer_id: str) -> CustomerDB:
        with self._lock:
            db = self._dbs.get(customer_id)
            if db is None:
                root = self.customer_root(customer_id)
                root.mkdir(parents=True, exist_ok=True)
                db = CustomerDB(root / "agent.db")
                migrate(db)
                self._dbs[customer_id] = db
            return db

    def context(self, customer, timezone: str = "UTC", services=None) -> CustomerContext:
        root = self.ensure_customer(customer.id)
        return CustomerContext(
            customer_id=customer.id, name=customer.name, phone=customer.phone_e164,
            root=root, db=self.get_db(customer.id), files_dir=root / "files",
            browser_profile_dir=root / "browser_profile", logs_dir=root / "logs",
            timezone=timezone, services=services)

    def close_all(self):
        with self._lock:
            for db in self._dbs.values():
                db.close()
            self._dbs.clear()


def migrate(db: CustomerDB):
    """Apply migrations/NNN_*.sql in order, tracked with PRAGMA user_version."""
    current = db.one("PRAGMA user_version")[0]
    for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = int(f.name.split("_", 1)[0])
        if version <= current:
            continue
        with db.lock:
            db.conn.execute("BEGIN")
            try:
                for stmt in _split_sql(f.read_text(encoding="utf-8")):
                    db.conn.execute(stmt)
                db.conn.execute(f"PRAGMA user_version = {version}")
                db.conn.execute("COMMIT")
            except Exception:
                db.conn.execute("ROLLBACK")
                raise
        log.info("Migrated %s to v%d", db.path, version)


def _split_sql(script: str) -> list[str]:
    stmts, buf = [], []
    for line in script.splitlines():
        if line.strip().startswith("--"):
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            stmts.append("\n".join(buf))
            buf = []
    if "".join(buf).strip():
        stmts.append("\n".join(buf))
    return [s for s in stmts if s.strip()]
