"""Email filter on a small local model: the MiniLM-L6 "student" trained in research/email_filter.

It answers the same questions as the LLM filter in email_watch.py (job? to-do? junk? matches rule n?) in
~13 ms on CPU with no AI request, and missed fewer important mails in testing (research/email_filter/REPORT.md).
Point EMAIL_FILTER_MODEL at a checkpoint folder (model_fp16.pt, config.json with the base model and the
val-tuned thresholds, tokenizer files). Loads once, thread-safe; any failure means "use the LLM filter".

The input format must match training exactly: research/email_filter/train_encoder.py (email_text, Filter).
"""
import json
import logging
import threading
from pathlib import Path

from app.util import ML_LOAD_LOCK

log = logging.getLogger(__name__)

HEADS = ["job", "todo", "junk", "rule"]
BODY_CHARS = 1500


def email_text(e: dict) -> str:
    return f"From: {e['from_raw']}\nSubject: {e['subject']}\n\n{e['body'][:BODY_CHARS]}"


def decide(p: dict, th: dict, n_builtin: int) -> tuple[bool, int]:
    """Probabilities -> (show it?, rule number), in parse_match's order: their own rules win (even over junk),
    then junk is dropped, then job (rule 1) or to-do (rule 2) mail is shown."""
    for i, x in enumerate(p["rules"]):
        if x > th["rule"]:
            return True, n_builtin + i + 1
    if p["junk"] > th["junk"]:
        return False, 0
    if p["job"] > th["job"]:
        return True, 1
    if p["todo"] > th["todo"]:
        return True, 2
    return False, 0


class StudentFilter:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._ready = self._failed = False
        self.th: dict = {}

    def load(self) -> bool:
        if self._ready or self._failed:
            return self._ready
        with self._lock, ML_LOAD_LOCK:
            if not (self._ready or self._failed):
                try:
                    self._load()
                    self._ready = True
                    log.info("Email filter: local model %s loaded", self.path.name)
                except Exception as e:
                    self._failed = True
                    log.warning("Local email filter disabled (using the AI filter): %s: %s", type(e).__name__, e)
        return self._ready

    def _load(self):
        import torch
        from transformers import AutoConfig, AutoModel, AutoTokenizer
        cfg = json.loads((self.path / "config.json").read_text(encoding="utf-8"))
        self.th, self.maxlen = cfg["thresholds"], cfg.get("maxlen", 256)
        weights = self.path / ("model_fp16.pt" if (self.path / "model_fp16.pt").exists() else "model.pt")
        sd = {k: v.float() for k, v in torch.load(weights, map_location="cpu", weights_only=True).items()}
        # Only the base model's architecture is needed (a tiny config file); every weight comes from the checkpoint.
        enc = AutoModel.from_config(AutoConfig.from_pretrained(cfg["base"]))
        enc.load_state_dict({k[4:]: v for k, v in sd.items() if k.startswith("enc.")})
        head = torch.nn.Linear(enc.config.hidden_size, len(HEADS))
        head.load_state_dict({"weight": sd["head.weight"], "bias": sd["head.bias"]})
        self.enc, self.head = enc.eval(), head.eval()
        self.tok = AutoTokenizer.from_pretrained(self.path)
        self._torch = torch

    def _forward(self, batch):
        h = self.enc(**batch).last_hidden_state
        m = batch["attention_mask"].unsqueeze(-1).to(h.dtype)
        return self._torch.sigmoid(self.head((h * m).sum(1) / m.sum(1)))  # mean pool, as in training

    def probs(self, email: dict, wants: list[str]) -> dict:
        text = email_text(email)
        with self._lock, self._torch.inference_mode():
            p = self._forward(self.tok([text], truncation=True, max_length=self.maxlen, return_tensors="pt"))[0]
            out = {"job": float(p[0]), "todo": float(p[1]), "junk": float(p[2]), "rules": []}
            if wants:
                pairs = self.tok(list(wants), [text] * len(wants), truncation="only_second", max_length=self.maxlen,
                                 padding=True, return_tensors="pt")
                out["rules"] = [float(x) for x in self._forward(pairs)[:, 3]]
        return out

    def check(self, email: dict, wants: list[str], n_builtin: int) -> tuple[bool, int] | None:
        """(show it?, rule number), or None if the model isn't available (then use the AI filter)."""
        if not self.load():
            return None
        return decide(self.probs(email, wants), self.th, n_builtin)
