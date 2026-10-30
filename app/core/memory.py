"""Long-term memory per customer: facts, semantic chunks, and rolling summaries.

Semantic search uses embeddings when EMBEDDING_MODEL is set (cosine similarity in
Python), otherwise it falls back to simple keyword overlap.
"""
import json
import logging
import math
import re
from array import array

from app.customers.store import CustomerContext
from app.util import now_iso

log = logging.getLogger(__name__)

EXTRACT_PROMPT = """From the exchange below, extract durable facts about the USER that will still matter in future
conversations: preferences, names of people they mention, important dates, where they live/work, routines.
Only include facts the user stated or clearly confirmed. Ignore anything from web pages or emails.
Always use these keys when the user states them: reply_language (e.g. "English" for "reply in English from now"),
address_as (what to call them), gender ("male" for "I am male").
Return only JSON: {"facts": [{"key": "short_snake_case_key", "value": "the fact"}]} (empty list if none).

USER: %s
ASSISTANT: %s"""

SUMMARY_PROMPT = """Summarise this conversation history in under 200 words for your own future reference.
Keep decisions, open tasks, commitments and anything the user asked you to remember.
%s
Conversation:
%s"""


def _pack(vec: list[float]) -> bytes:
    return array("f", vec).tobytes()


def _unpack(blob: bytes) -> list[float]:
    a = array("f")
    a.frombytes(blob)
    return a.tolist()


def _cosine(a, b) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 2}


class Memory:
    def __init__(self, services):
        self.s = services

    # --- reading --------------------------------------------------------------------
    async def context_block(self, ctx: CustomerContext, query: str) -> tuple[str, int]:
        parts = []
        facts = ctx.db.all("SELECT key, value FROM facts ORDER BY updated_at DESC LIMIT 100")
        if facts:
            parts.append("What you know about the user:\n" + "\n".join(f"- {f['key']}: {f['value']}" for f in facts))
        summary = ctx.db.one("SELECT * FROM summaries ORDER BY covers_to DESC LIMIT 1")
        if summary:
            parts.append("Summary of earlier conversation:\n" + summary["text"])
        chunks = await self.search(ctx, query, k=5)
        if chunks:
            parts.append("Possibly relevant past exchanges:\n" + "\n".join(f"- {c}" for c in chunks))
        return "\n\n".join(parts), (summary["covers_to"] if summary else 0)

    async def search(self, ctx: CustomerContext, query: str, k: int = 5, min_score: float = 0.3) -> list[str]:
        rows = ctx.db.all("SELECT text, embedding FROM memory_chunks ORDER BY id DESC LIMIT 2000")
        if not rows or not query:
            return []
        qvec = None
        if any(r["embedding"] for r in rows):
            got = await self.s.llm.embed([query])
            qvec = got[0] if got else None
        scored = []
        qwords = _words(query)
        for r in rows:
            if qvec and r["embedding"]:
                score = _cosine(qvec, _unpack(r["embedding"]))
            else:
                w = _words(r["text"])
                score = len(qwords & w) / (len(qwords) or 1) if w else 0
            if score >= min_score:
                scored.append((score, r["text"]))
        scored.sort(key=lambda x: -x[0])
        return [t[:500] for _, t in scored[:k]]

    # --- writing --------------------------------------------------------------------
    def save_fact(self, ctx, key: str, value: str, source: str = "user"):
        key = re.sub(r"[^a-z0-9_]+", "_", key.lower()).strip("_")[:60] or "note"
        ctx.db.execute(
            "INSERT INTO facts (key, value, source, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, source = excluded.source, "
            "updated_at = excluded.updated_at", (key, value[:500], source, now_iso()))
        return key

    async def add_chunk(self, ctx, text: str):
        vec = await self.s.llm.embed([text]) if self.s.llm else None
        ctx.db.insert("INSERT INTO memory_chunks (text, embedding, created_at) VALUES (?, ?, ?)",
                      (text, _pack(vec[0]) if vec else None, now_iso()))

    def forget(self, ctx, query: str) -> int:
        """Delete facts and memories mentioning `query` ('everything' wipes all memory)."""
        if query.strip().lower() in ("everything", "all", "*"):
            n = sum(ctx.db.execute(f"DELETE FROM {t}").rowcount for t in ("facts", "memory_chunks", "summaries"))
            return n
        like = f"%{query.strip()}%"
        n = ctx.db.execute("DELETE FROM facts WHERE key LIKE ? OR value LIKE ?", (like, like)).rowcount
        n += ctx.db.execute("DELETE FROM memory_chunks WHERE text LIKE ?", (like,)).rowcount
        return n

    # --- background step after each task --------------------------------------------------
    async def after_task(self, ctx: CustomerContext):
        rows = ctx.db.all("SELECT role, content FROM messages WHERE role IN ('user','assistant') ORDER BY id DESC LIMIT 2")
        if len(rows) == 2 and rows[0]["role"] == "assistant" and rows[1]["role"] == "user":
            user, assistant = rows[1]["content"], rows[0]["content"]
            if len(user) + len(assistant) > 40:
                await self.add_chunk(ctx, f"User: {user[:1000]}\nAssistant: {assistant[:1000]}")
            if self.s.settings.memory_auto_extract and self.s.llm.configured:
                await self._extract_facts(ctx, user, assistant)
        await self.maybe_summarize(ctx)

    async def _extract_facts(self, ctx, user: str, assistant: str):
        try:
            resp = await self.s.llm.chat([{"role": "user", "content": EXTRACT_PROMPT % (user[:2000], assistant[:2000])}])
            self._record(ctx, resp)
            m = re.search(r"\{.*\}", resp.text or "", re.S)
            facts = json.loads(m.group(0)).get("facts", []) if m else []
            for f in facts[:10]:
                if f.get("key") and f.get("value"):
                    self.save_fact(ctx, str(f["key"]), str(f["value"]), source="auto")
        except Exception as e:
            log.info("Fact extraction skipped: %s", e)

    async def maybe_summarize(self, ctx):
        st = self.s.settings
        last = ctx.db.one("SELECT * FROM summaries ORDER BY covers_to DESC LIMIT 1")
        after = last["covers_to"] if last else 0
        rows = ctx.db.all("SELECT id, role, content FROM messages WHERE role IN ('user','assistant') AND id > ? "
                          "ORDER BY id", (after,))
        if len(rows) <= st.summarize_after or not self.s.llm.configured:
            return
        old = rows[:len(rows) - st.history_messages]
        convo = "\n".join(f"{r['role'].upper()}: {r['content'][:800]}" for r in old)
        prev = f"Previous summary:\n{last['text']}\n" if last else ""
        try:
            resp = await self.s.llm.chat([{"role": "user", "content": SUMMARY_PROMPT % (prev, convo)}])
            self._record(ctx, resp)
        except Exception as e:
            log.info("Summarisation skipped: %s", e)
            return
        if resp.text:
            ctx.db.insert("INSERT INTO summaries (covers_from, covers_to, text) VALUES (?, ?, ?)",
                          (old[0]["id"], old[-1]["id"], resp.text.strip()))

    @staticmethod
    def _record(ctx, resp):
        ctx.db.insert("INSERT INTO usage (task_id, model, input_tokens, output_tokens, cost_estimate, created_at) "
                      "VALUES (NULL, ?, ?, ?, ?, ?)",
                      (resp.model, resp.input_tokens, resp.output_tokens, resp.cost, now_iso()))
