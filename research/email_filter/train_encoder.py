"""Train a small encoder (student) as the email filter.

Two input shapes share one backbone:
    email only          -> heads job / todo / junk       (the production filter's three questions)
    (rule, email) pair  -> head  rule                    (user-defined rules, any wording)
Final decision = parse_match's order: any rule matches -> notify; elif junk -> skip; elif job or todo -> notify.

Labels: --labels gt (synthetic ground truth), teacher (llama3.2:3b's own answers, see label_teacher.py:
what you'd have on real unlabelled mail), or mix. Thresholds are chosen on VAL only: the highest-accuracy
setting whose important-email recall is at least --min-recall (default 1.0); test sets are never looked at
until the end.

    .venv/Scripts/python.exe train_encoder.py --base cross-encoder/nli-deberta-v3-xsmall --name dxs
"""
import argparse
import json
import random
import time
from pathlib import Path

import numpy as np
import torch

from common import ResourceMonitor, load, save_result, score, score_test_a

HERE = Path(__file__).parent
HEADS = ["job", "todo", "junk", "rule"]

RULE_FORMS = ["mails from {x}", "emails from {x}", "anything from {x}", "messages by {x}", "updates from {x}"]
TOPIC_FORMS = ["anything about {x}", "emails about {x}", "{x} related mails", "mails mentioning {x}"]


def email_text(r):
    return f"From: {r['from_raw']}\nSubject: {r['subject']}\n\n{r['body'][:1500]}"


def augment_rules(rows, rnd, n=3000):
    """Extra (rule, email, match) pairs built from sender names / organisations actually in the emails, so the
    rule head learns 'mails from X' and 'anything about X' in general, not just the handful of rule templates."""
    out = []
    for _ in range(n):
        r = rnd.choice(rows)
        name = r["from_raw"].split("<")[0].strip().strip('"')
        if not name:
            continue
        if rnd.random() < 0.6:
            words = name.split()
            x = name if rnd.random() < .5 or len(words) < 2 else rnd.choice([w for w in words if len(w) > 2] or words)
            form = rnd.choice(RULE_FORMS)
            out.append((form.format(x=x), r, True))
            other = rnd.choice(rows)
            if x.lower() not in email_text(other).lower():
                out.append((form.format(x=x), other, False))
        else:
            toks = [w.strip(".,:!?") for w in r["subject"].split() if len(w) > 4 and w[0].isupper()]
            if not toks:
                continue
            x = rnd.choice(toks)
            form = rnd.choice(TOPIC_FORMS)
            out.append((form.format(x=x), r, True))
            other = rnd.choice(rows)
            if x.lower() not in email_text(other).lower():
                out.append((form.format(x=x), other, False))
    return out


def build_examples(rows, labels, rnd, augment=True):
    """-> list of (text_a, text_b|None, head_mask[4], target[4])."""
    ex = []
    for r in rows:
        lab = r if labels == "gt" else r.get("teacher") or r
        ex.append((email_text(r), None, [1, 1, 1, 0], [lab["job"], lab["todo"], lab["junk"], 0]))
        for i, rule in enumerate(r.get("rules") or []):
            hit = (lab.get("rule_match") == i) if labels == "gt" else bool((lab.get("rules_hit") or {}).get(str(i)))
            ex.append((rule, email_text(r), [0, 0, 0, 1], [0, 0, 0, int(hit)]))
    if augment:
        for rule, r, hit in augment_rules(rows, rnd):
            ex.append((rule, email_text(r), [0, 0, 0, 1], [0, 0, 0, int(hit)]))
    return ex


class Student(torch.nn.Module):
    def __init__(self, base):
        super().__init__()
        from transformers import AutoModel
        self.enc = AutoModel.from_pretrained(base, dtype=torch.float32)  # v5 defaults to the stored dtype (fp16 for some)
        self.head = torch.nn.Linear(self.enc.config.hidden_size, len(HEADS))

    def forward(self, **kw):
        h = self.enc(**kw).last_hidden_state
        m = kw["attention_mask"].unsqueeze(-1).to(h.dtype)
        pooled = (h * m).sum(1) / m.sum(1)  # mean pool: works for NLI / sentence / MLM backbones alike
        return self.head(pooled)


class Filter:
    """Inference wrapper: one forward for the email + one per user rule (batched)."""

    def __init__(self, model, tok, maxlen, dev, th=None):
        self.m, self.tok, self.maxlen, self.dev = model.eval(), tok, maxlen, dev
        self.th = th or {"job": 0.5, "todo": 0.5, "junk": 0.5, "rule": 0.5}

    @torch.inference_mode()
    def probs(self, r):
        a = [email_text(r)] + list(r.get("rules") or [])
        b = [None] + [email_text(r)] * len(r.get("rules") or [])
        enc_e = self.tok(a[:1], truncation=True, max_length=self.maxlen, return_tensors="pt").to(self.dev)
        p = torch.sigmoid(self.m(**enc_e)).float()[0].tolist()
        out = {"job": p[0], "todo": p[1], "junk": p[2], "rules": []}
        if len(a) > 1:
            enc_r = self.tok(a[1:], b[1:], truncation="only_second", max_length=self.maxlen, padding=True,
                             return_tensors="pt").to(self.dev)
            out["rules"] = torch.sigmoid(self.m(**enc_r))[:, 3].float().tolist()
        return out

    def decide(self, p, th=None):
        th = th or self.th
        if any(x > th["rule"] for x in p["rules"]):
            return True
        if p["junk"] > th["junk"]:
            return False
        return p["job"] > th["job"] or p["todo"] > th["todo"]


def tune_thresholds(f, val_rows, val_probs, min_recall):
    """Grid over thresholds on VAL. Among settings with important recall >= min_recall, maximise accuracy
    (ties -> fewer false alerts). Falls back to the max-recall setting if none reaches min_recall."""
    grid = [0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95]
    best = None
    for tj in grid:
        for tk in grid:
            for tr in grid:
                th = {"job": tj, "todo": tj, "junk": tk, "rule": tr}
                preds = [{"notify": f.decide(p, th)} for p in val_probs]
                s = score(val_rows, preds, [0.0] * len(preds))
                key = (s["important_recall"] >= min_recall, s["important_recall"] if s["important_recall"] < min_recall else 0,
                       s["accuracy"], -s["fp"])
                if best is None or key > best[0]:
                    best = (key, th, s)
    return best[1], best[2]


def evaluate(f, sets, val_rows=None):
    res = {}
    for name in sets:
        rows = val_rows if name == "val" and val_rows is not None else load(name)
        preds, times = [], []
        for r in rows:
            t = time.perf_counter()
            p = f.probs(r)
            preds.append({"notify": f.decide(p), "p": p})
            times.append(time.perf_counter() - t)
        res[name] = score_test_a(rows, preds, times) if name == "test_a" else score(rows, preds, times)
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--labels", default="gt", choices=["gt", "teacher", "mix"])
    ap.add_argument("--epochs", type=int, default=3)
    ap.add_argument("--lr", type=float, default=3e-5)
    ap.add_argument("--bs", type=int, default=16)
    ap.add_argument("--maxlen", type=int, default=256)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--min-recall", type=float, default=1.0)
    ap.add_argument("--no-amp", action="store_true", help="train in fp32 (deberta-v3-small NaNs under bf16)")
    ap.add_argument("--pos-weight", type=float, default=1.0, help="up-weights positives of job/todo/rule")
    a = ap.parse_args()

    from transformers import AutoTokenizer
    random.seed(a.seed), np.random.seed(a.seed), torch.manual_seed(a.seed)
    rnd = random.Random(a.seed)
    dev = "cuda" if torch.cuda.is_available() else "cpu"
    tok = AutoTokenizer.from_pretrained(a.base)
    model = Student(a.base).to(dev)

    train = load("train")
    if a.labels != "gt":
        teach = {r["id"]: r for r in load("train_teacher")}
        train = [{**r, "teacher": teach[r["id"]]} for r in train if r["id"] in teach]
    ex = build_examples(train, "gt" if a.labels == "gt" else "teacher", rnd)
    if a.labels == "mix":
        ex += build_examples(train, "gt", rnd, augment=False)
    val_rows = load("val")
    print(f"{len(ex)} training examples, {len(val_rows)} val emails, device {dev}", flush=True)

    opt = torch.optim.AdamW(model.parameters(), lr=a.lr, weight_decay=0.01)
    steps = a.epochs * (len(ex) // a.bs + 1)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=a.lr, total_steps=steps, pct_start=0.1)
    pw = torch.tensor([a.pos_weight, a.pos_weight, 1.0, a.pos_weight], device=dev)
    t0 = time.time()
    model.train()
    for ep in range(a.epochs):
        rnd.shuffle(ex)
        tot = 0.0
        for i in range(0, len(ex), a.bs):
            batch = ex[i:i + a.bs]
            singles = [b for b in batch if b[1] is None]
            pairs = [b for b in batch if b[1] is not None]
            loss = 0.0
            for group in (singles, pairs):
                if not group:
                    continue
                if group[0][1] is None:
                    enc = tok([g[0] for g in group], truncation=True, max_length=a.maxlen, padding=True,
                              return_tensors="pt")
                else:
                    enc = tok([g[0] for g in group], [g[1] for g in group], truncation="only_second",
                              max_length=a.maxlen, padding=True, return_tensors="pt")
                with torch.autocast(dev, dtype=torch.bfloat16, enabled=dev == "cuda" and not a.no_amp):
                    logits = model(**enc.to(dev)).float()
                mask = torch.tensor([g[2] for g in group], device=dev, dtype=torch.float)
                tgt = torch.tensor([g[3] for g in group], device=dev, dtype=torch.float)
                l = torch.nn.functional.binary_cross_entropy_with_logits(logits, tgt, pos_weight=pw, reduction="none")
                loss = loss + (l * mask).sum() / mask.sum().clamp(min=1) * len(group) / len(batch)
            opt.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            opt.step()
            sched.step()
            tot += float(loss)
        print(f"epoch {ep + 1}: loss {tot / (len(ex) / a.bs):.4f} ({time.time() - t0:.0f}s)", flush=True)

    out = HERE / "runs" / f"enc_{a.name}"
    out.mkdir(parents=True, exist_ok=True)
    torch.save(model.state_dict(), out / "model.pt")
    tok.save_pretrained(out)

    f = Filter(model, tok, a.maxlen, dev)
    val_probs = [f.probs(r) for r in val_rows]
    f.th, vs = tune_thresholds(f, val_rows, val_probs, a.min_recall)
    print(f"val-tuned thresholds {f.th}: val acc {vs['accuracy']} recall {vs['important_recall']}")
    (out / "config.json").write_text(json.dumps({**vars(a), "thresholds": f.th}, indent=1))

    params = sum(p.numel() for p in model.parameters())
    rec = {"kind": "encoder", "name": f"enc:{a.name}", "base": a.base, "labels": a.labels, "params_m": round(params / 1e6, 1),
           "size_mb": round(params * 2 / 2**20), "thresholds": f.th, "train_s": round(time.time() - t0)}
    for d in ["cuda", "cpu"] if dev == "cuda" else ["cpu"]:
        m = model.to(d)
        m = m.float()  # fp32 everywhere: some backbones (ModernBERT) break under .half()
        fd = Filter(m, tok, a.maxlen, d, f.th)
        idle = ResourceMonitor.gpu_used_mb()
        torch.cuda.empty_cache() if dev == "cuda" else None
        with ResourceMonitor(procs=(), self_rss=True) as mon:
            res = evaluate(fd, ["val", "test_a", "test_b"], val_rows)
        rec[d] = {**res, **mon.report(idle)}
        for s, v in res.items():
            print(f"[{d}] {s}: {v['correct']}/{v['n']} recall {v['important_recall']} prec {v['important_precision']} "
                  f"missed {v['missed'][:10]} false {v['false_alerts'][:10]} p50 {v['lat_p50_ms']}ms "
                  f"p95 {v['lat_p95_ms']}ms" + (f" rules {v['rules_ok']}/{v['rules_n']}" if s == 'test_a' else ""))
    save_result(rec)


if __name__ == "__main__":
    main()
