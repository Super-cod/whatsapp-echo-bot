"""Small shared helpers."""
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

# The local models (reaction picker, email filter) load on background threads; importing transformers /
# sentence-transformers from two threads at once fails ("cannot import name ..."), so loads take turns.
ML_LOAD_LOCK = threading.Lock()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return utcnow().isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def normalize_phone(raw: str) -> str:
    """Return E.164 form (+<digits>). WhatsApp sends numbers without the '+'."""
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        raise ValueError(f"Not a phone number: {raw!r}")
    return "+" + digits


def connect_sqlite(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def whatsapp_text(text: str) -> str:
    """Markdown the model writes anyway -> what WhatsApp actually renders (no stray ** or #)."""
    import re
    t = re.sub(r"```[a-zA-Z]*\n?", "", text)                            # code fences
    t = re.sub(r"\*\*(.+?)\*\*", r"*\1*", t)                             # **bold** -> *bold*
    t = re.sub(r"__(.+?)__", r"_\1_", t)                                # __it__ -> _it_
    t = re.sub(r"`([^`\n]+)`", r"\1", t)                                # `code` -> code
    t = re.sub(r"!?\[([^\]\n]+)\]\((https?://[^)\s]+)\)",                 # [text](url) -> text: url
               lambda m: m.group(2) if m.group(1).strip() in m.group(2) else f"{m.group(1)}: {m.group(2)}", t)
    t = re.sub(r"(?m)^[ 	]{0,3}#{1,6}[ 	]+(.+?)[ 	]*#*[ 	]*$", r"*\1*", t)       # # Heading -> *Heading*
    t = re.sub(r"(?m)^([ 	]*)[-*+][ 	]+", r"\1• ", t)                        # - item -> • item
    t = re.sub(r"\*\*+", "", t)                                          # leftover ** pairs
    t = re.sub(r"(?m)^\*(\S[^*\n]*?:)\*\s", r"\1 ", t)                    # *Label:* at line start -> Label:
    t = re.sub(r"(?m)^([ 	]*• )\*([^*\n]+?:)\*\s", r"\1\2 ", t)            # • *Citi:* x -> • Citi: x
    return re.sub(r"\n{3,}", "\n\n", t).strip()
