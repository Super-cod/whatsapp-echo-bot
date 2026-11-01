"""Feeling reactions (😂 🙏 🎉 …) picked by a small local embedding model: zero LLM requests.

Every example in reaction_examples.yaml is embedded once (cached in data/cache/reaction_examples.npz,
keyed by a hash of the YAML + model name). A message is embedded and compared with each class:
score = mean of its top-3 cosine similarities to that class's examples. We react only when the best
class is clear (score >= threshold, and ahead of the runner-up by >= margin) and isn't "serious"
(illness, death, money trouble, distress), which blocks reacting altogether.

Nothing here may raise or delay a reply: any failure is logged once and means "no reaction".
"""
import asyncio
import hashlib
import logging
import re
import threading
from pathlib import Path
from typing import Callable

import yaml

from app.util import ML_LOAD_LOCK

log = logging.getLogger(__name__)

EXAMPLES = Path(__file__).with_name("reaction_examples.yaml")
BLOCKING = "serious"
TOP_K = 3

Embedder = Callable[[list[str]], "object"]  # texts -> (n, dim) array of L2-normalized vectors


class ReactionPicker:
    def __init__(self, model_name: str, threshold: float = 0.65, margin: float = 0.05,
                 examples_path: Path = EXAMPLES, cache_dir: Path | None = None, embedder: Embedder | None = None):
        self.model_name = model_name
        self.threshold, self.margin = threshold, margin
        self.examples_path = Path(examples_path)
        self.cache_dir = cache_dir
        self._embed_fn = embedder
        self._lock = threading.Lock()
        self._ready = False
        self._failed = False
        self.emojis: dict[str, str | None] = {}
        self.min_score: dict[str, float] = {}
        self._classes: list[str] = []
        self._matrix = None   # (n_examples, dim)
        self._labels = None   # (n_examples,) class index per example

    @classmethod
    def from_settings(cls, settings) -> "ReactionPicker":
        return cls(settings.reaction_model, settings.reaction_threshold, settings.reaction_margin,
                   cache_dir=settings.data_dir / "cache")

    @property
    def feeling_emojis(self) -> set[str]:
        return {e for e in self.emojis.values() if e}

    # --- loading (once per process, thread-safe) ---------------------------------------------
    def load(self) -> bool:
        if self._ready or self._failed:
            return self._ready
        with self._lock, ML_LOAD_LOCK:
            if self._ready or self._failed:
                return self._ready
            try:
                self._load()
                self._ready = True
            except Exception as e:
                self._failed = True
                log.warning("Reaction picker disabled (no feeling reactions until restart): %s: %s",
                            type(e).__name__, e)
        return self._ready

    def _load(self):
        import numpy as np
        raw = self.examples_path.read_bytes()
        data = yaml.safe_load(raw)
        self.emojis = {k: (v or None) for k, v in data["emojis"].items()}
        self.min_score = {k: float(v) for k, v in (data.get("min_score") or {}).items()}
        self._classes = list(data["examples"])
        texts, labels = [], []
        for i, name in enumerate(self._classes):
            for t in data["examples"][name]:
                texts.append(str(t))
                labels.append(i)
        key = hashlib.sha256(raw + b"\0" + self.model_name.encode()).hexdigest()
        cache = self.cache_dir / "reaction_examples.npz" if self.cache_dir else None
        matrix = None
        if cache and cache.exists():
            try:
                with np.load(cache, allow_pickle=False) as z:
                    if str(z["key"]) == key:
                        matrix = z["vectors"]
            except Exception as e:
                log.info("Rebuilding reaction cache (%s)", e)
        if matrix is None:
            matrix = self._embed(texts)
            if cache:
                cache.parent.mkdir(parents=True, exist_ok=True)
                np.savez(cache, key=np.array(key), vectors=matrix)
                log.info("Reaction picker: embedded %d examples with %s", len(texts), self.model_name)
        self._matrix = np.asarray(matrix, dtype=np.float32)
        self._labels = np.asarray(labels)
        self._embed(["warm up"])  # load the model now (the cache only saves embedding the examples)

    def _embed(self, texts: list[str]):
        import numpy as np
        if self._embed_fn is None:
            from sentence_transformers import SentenceTransformer
            model = SentenceTransformer(self.model_name, device="cpu")
            prefix = "query: " if "e5" in self.model_name.lower() else ""  # e5 models expect it on every text
            self._embed_fn = lambda xs: model.encode([prefix + x for x in xs], normalize_embeddings=True,
                                                     convert_to_numpy=True, show_progress_bar=False)
        vecs = np.asarray(self._embed_fn(texts), dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return vecs / np.where(norms == 0, 1, norms)

    # --- scoring -------------------------------------------------------------------------------
    def scores(self, text: str) -> dict[str, float]:
        import numpy as np
        v = self._embed([text])[0]
        sims = self._matrix @ v
        out = {}
        for i, name in enumerate(self._classes):
            s = np.sort(sims[self._labels == i])[::-1][:TOP_K]
            out[name] = float(s.mean()) if len(s) else 0.0
        return out

    def decide(self, scores: dict[str, float], threshold: float | None = None,
               margin: float | None = None) -> tuple[str | None, str]:
        """-> (class to react with, or None; why)."""
        threshold = self.threshold if threshold is None else threshold
        margin = self.margin if margin is None else margin
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        if not ranked:
            return None, "no classes"
        (best, top), second = ranked[0], (ranked[1][1] if len(ranked) > 1 else 0.0)
        if best == BLOCKING:
            return None, "serious"
        if top < max(threshold, self.min_score.get(best, 0.0)):
            return None, f"below threshold ({top:.2f})"
        if top - second < margin:
            return None, f"too close ({top:.2f} vs {second:.2f})"
        return best, "ok"

    def pick_reaction(self, text: str) -> tuple[str | None, dict]:
        """The emoji to react with (or None) plus the scores, for logging. Never raises."""
        try:
            if not self.load():
                return None, {"reason": "picker unavailable"}
            scores = self.scores(text)
            best, why = self.decide(scores)
            return (self.emojis.get(best) if best else None), {
                "scores": {k: round(v, 3) for k, v in sorted(scores.items(), key=lambda kv: -kv[1])},
                "class": best, "reason": why}
        except Exception as e:
            log.warning("Reaction picker failed on a message: %s: %s", type(e).__name__, e)
            return None, {"reason": f"error: {type(e).__name__}"}

    async def apick(self, text: str) -> tuple[str | None, dict]:
        """pick_reaction off the event loop."""
        try:
            return await asyncio.to_thread(self.pick_reaction, text)
        except Exception as e:  # e.g. the thread pool is shutting down
            return None, {"reason": f"error: {type(e).__name__}"}


_ONLY_DIGITS = re.compile(r"[\d\s\-+().]*")


def should_skip(text: str | None, *, has_media: bool = False, button_id: str | None = None,
                yes_no_words: set[str] = frozenset()) -> str | None:
    """Why this message gets no feeling reaction at all (None = run the picker)."""
    t = (text or "").strip()
    if button_id:
        return "button tap"
    if not t:
        return "media only" if has_media else "empty"
    if len(t) < 2:
        return "too short"
    if _ONLY_DIGITS.fullmatch(t):
        return "only digits"
    if t.lower().rstrip(".!") in yes_no_words:
        return "yes/no"
    return None


def feeling_budget_ok(db, every: int, feeling: set[str]) -> bool:
    """At most one feeling reaction per `every` user messages (👀 / 👍 don't count)."""
    if every <= 1 or not feeling:
        return True
    marks = ",".join("?" * len(feeling))
    last = db.one(f"SELECT MAX(id) FROM messages WHERE role = 'user' AND reaction IN ({marks})", tuple(feeling))[0]
    if last is None:
        return True
    since = db.one("SELECT COUNT(*) FROM messages WHERE role = 'user' AND id >= ?", (last,))[0]
    return since > every
