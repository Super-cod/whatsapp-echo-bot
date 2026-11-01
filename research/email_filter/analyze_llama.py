"""Structural analysis of llama3.2:3b on the email task (VAL calibration emails only -- never test).

    .venv/Scripts/python.exe analyze_llama.py check        # engine == Ollama? (decisions on test_a, sanity only)
    .venv/Scripts/python.exe analyze_llama.py layers       # block influence, single-layer ablation, greedy removal
    .venv/Scripts/python.exe analyze_llama.py units        # head + MLP-neuron Taylor importance, simulated pruning

Every measurement uses the production prompt, rendered with Ollama's template; the answer JSON is
teacher-forced with the ground-truth slot values and each slot is read as logit(true) - logit(false).
Results -> results/analysis_*.json
"""
import json
import os
import random
import sys
import time

import numpy as np
import torch

from common import RESULTS, load
from eval_ollama import messages
from llama_engine import Engine, decide

N_CAL = 48


def slot_spec(r):
    keys = ["job", "todo", "junk"] + [f"r{i}" for i in range(1, len(r.get("rules") or []) + 1)]
    vals = [bool(r.get("job")), bool(r.get("todo")), bool(r.get("junk"))] + \
           [r.get("rule_match") == i for i in range(len(r.get("rules") or []))]
    return keys, vals


def calibration(n=N_CAL, seed=0):
    rows = load("val")
    rnd = random.Random(seed)
    pos = [r for r in rows if r["notify"]]
    neg = [r for r in rows if not r["notify"]]
    ruled = [r for r in rows if r.get("rule_match") is not None]
    pick = rnd.sample(ruled, n // 6) + rnd.sample(pos, n // 3) + rnd.sample(neg, n - n // 6 - n // 3)
    return pick


class Task:
    def __init__(self, eng, rows, use_gt_values=True):
        self.eng, self.rows = eng, rows
        self.items = []
        for r in rows:
            keys, vals = slot_spec(r)
            ids, pos = eng.answer_tokens(messages("prod", r)[0]["content"], keys, vals)
            self.items.append((keys, vals, ids, pos, len(r.get("rules") or [])))

    def run(self, skip=(), grad=False):
        hs, bi = self.eng.forward_many([it[2] for it in self.items], skip=skip, grad_masks=grad, record_io=not grad and not skip)
        return self.eng.slot_margins(hs, [it[3] for it in self.items]), bi

    def metrics(self, margins, ref=None):
        slot_ok = slot_n = dec_ok = tp = fn = fp = 0
        fid = []
        for k, (it, m, r) in enumerate(zip(self.items, margins, self.rows)):
            keys, vals = it[0], it[1]
            mm = m.tolist()
            slot_ok += sum((x > 0) == v for x, v in zip(mm, vals))
            slot_n += len(vals)
            d = decide(keys, mm, it[4])
            dec_ok += d == r["notify"]
            tp += d and r["notify"]
            fn += (not d) and r["notify"]
            fp += d and not r["notify"]
            # signed margin toward the correct answer, clipped: a smooth "how sure and right" signal
            fid.extend(float(np.clip(x if v else -x, -10, 10)) for x, v in zip(mm, vals))
        return {"slot_acc": round(slot_ok / slot_n, 4), "dec_acc": round(dec_ok / len(self.rows), 4),
                "recall": round(tp / max(1, tp + fn), 4), "fn": fn, "fp": fp, "mean_margin": round(float(np.mean(fid)), 3)}

    def loss(self, margins):
        """-log p(correct value) over the true/false pair, summed over slots."""
        tot = 0
        for it, m in zip(self.items, margins):
            y = torch.tensor([1.0 if v else -1.0 for v in it[1]], device=m.device)
            tot = tot + torch.nn.functional.softplus(-y * m).sum()
        return tot


def cmd_check():
    """Decisions of the engine vs ground truth on test_a, to confirm the reconstruction matches the model
    Ollama runs (Ollama got 19/20 with d3 missed). Not used for any selection."""
    eng = Engine(keep_on_gpu=int(os.environ.get("KEEP_LAYERS", 11)))
    rows = [r for r in load("test_a") if r["set"] == "main"]
    # free-running slot decisions: slot j is conditioned on the model's own answers to slots < j.
    # Layer-major: one pass over all emails per slot.
    t0 = time.time()
    specs = [slot_spec(r)[0] for r in rows]
    vals = [[] for _ in rows]
    with torch.inference_mode():
        for j in range(max(len(k) for k in specs)):
            idx = [k for k in range(len(rows)) if j < len(specs[k])]
            built = [eng.answer_tokens(messages("prod", rows[k])[0]["content"], specs[k][:j + 1], vals[k] + [False])
                     for k in idx]
            hs, _ = eng.forward_many([b[0] for b in built])
            for k, m in zip(idx, eng.slot_margins(hs, [b[1] for b in built])):
                vals[k].append(float(m[-1]) > 0)
    ok = 0
    for r, keys, v in zip(rows, specs, vals):
        d = decide(keys, [1 if x else -1 for x in v], len(r["rules"]))
        ok += d == r["notify"]
        print(r["id"], "want", r["notify"], "got", d, dict(zip(keys, v)), flush=True)
    print("correct", ok, "/", len(rows), f"({time.time() - t0:.0f}s)")


def cmd_layers(greedy_steps=12):
    eng = Engine(keep_on_gpu=int(os.environ.get("KEEP_LAYERS", 11)))
    task = Task(eng, calibration())
    t0 = time.time()
    with torch.inference_mode():
        full, bi = task.run()
    base = task.metrics(full)
    print(f"full model on {len(task.rows)} cal emails: {base}  ({time.time() - t0:.0f}s/pass)", flush=True)
    res = {"n_cal": len(task.rows), "full": base, "block_influence": bi, "single": {}, "greedy": []}
    with torch.inference_mode():
        for i in range(eng.n_layers):
            m, _ = task.run(skip={i})
            res["single"][i] = task.metrics(m)
            print(f"skip {i:2d}: BI {bi[i]:.3f}  {res['single'][i]}", flush=True)
        removed = set()
        for step in range(greedy_steps):
            cands = []
            for i in range(eng.n_layers):
                if i in removed:
                    continue
                m, _ = task.run(skip=removed | {i})
                met = task.metrics(m)
                cands.append(((met["dec_acc"], met["slot_acc"], met["mean_margin"]), i, met))
            cands.sort(reverse=True)
            _, i, met = cands[0]
            removed.add(i)
            res["greedy"].append({"removed": sorted(removed), "added": i, **met})
            print(f"greedy {step + 1}: drop {i} -> {sorted(removed)} {met}", flush=True)
            (RESULTS / "analysis_layers.json").write_text(json.dumps(res, indent=1))
    (RESULTS / "analysis_layers.json").write_text(json.dumps(res, indent=1))


def cmd_units():
    """Head / neuron Taylor importance |dL/dmask| (mask = 1), then simulated global pruning curves."""
    eng = Engine(keep_on_gpu=int(os.environ.get("KEEP_LAYERS", 0)))
    cfg = eng.cfg
    task = Task(eng, calibration())
    L, H, F = eng.n_layers, cfg.num_attention_heads, cfg.intermediate_size
    head_imp = torch.zeros(L, H)
    neur_imp = torch.zeros(L, F)
    # Per item (memory): masks with grad, model weights frozen. Recompute-per-item keeps VRAM small.
    for k in range(len(task.items)):
        masks = {i: {"head_mask": torch.ones(H, device="cuda", requires_grad=True),
                     "neuron_mask": torch.ones(F, device="cuda", requires_grad=True)} for i in range(L)}
        eng.hooks = masks
        sub = Task.__new__(Task)
        sub.eng, sub.rows, sub.items = eng, [task.rows[k]], [task.items[k]]
        m, _ = sub.run(grad=True)
        sub.loss(m).backward()
        for i in range(L):
            head_imp[i] += masks[i]["head_mask"].grad.abs().cpu()
            neur_imp[i] += masks[i]["neuron_mask"].grad.abs().float().cpu()
        if k % 8 == 0:
            print(f"importance {k}/{len(task.items)}", flush=True)
    eng.hooks = {}
    torch.save({"head": head_imp, "neuron": neur_imp}, RESULTS / "unit_importance.pt")
    res = {"head_imp_by_layer": head_imp.sum(1).tolist(), "neuron_imp_by_layer": neur_imp.sum(1).tolist(),
           "head_prune": {}, "neuron_prune": {}}
    with torch.inference_mode():
        for frac in (0.1, 0.2, 0.3, 0.5):
            thr = head_imp.flatten().kthvalue(int(frac * L * H)).values
            eng.hooks = {i: {"head_mask": (head_imp[i] > thr).half().cuda()} for i in range(L)}
            res["head_prune"][frac] = task.metrics(task.run()[0])
            print(f"prune {frac:.0%} heads: {res['head_prune'][frac]}", flush=True)
        for frac in (0.1, 0.2, 0.3, 0.5):
            thr = neur_imp.flatten().kthvalue(int(frac * L * F)).values
            eng.hooks = {i: {"neuron_mask": (neur_imp[i] > thr).half().cuda()} for i in range(L)}
            res["neuron_prune"][frac] = task.metrics(task.run()[0])
            print(f"prune {frac:.0%} MLP neurons: {res['neuron_prune'][frac]}", flush=True)
    eng.hooks = {}
    (RESULTS / "analysis_units.json").write_text(json.dumps(res, indent=1))


PRUNE_SETS = {"full": [], "g2": [12, 25], "g4": [12, 17, 19, 25], "bi4": [20, 21, 22, 23],
              "bi8": [18, 19, 20, 21, 22, 23, 24, 25], "g8": [12, 13, 16, 17, 19, 23, 25, 27]}


def cmd_evalprune():
    """End-to-end decisions of layer-pruned variants on the TEST sets, decoded free-running exactly like
    cmd_check (each slot conditioned on the model's own earlier answers). Same weights as the GGUFs made by
    prune_gguf.py (those copy the kept blocks byte for byte)."""
    from common import save_result, score, score_test_a
    eng = Engine(keep_on_gpu=int(os.environ.get("KEEP_LAYERS", 28)))
    for name, drop in PRUNE_SETS.items():
        rec = {"kind": "llama-pruned-torch", "name": f"l3b-{name}", "dropped": drop,
               "layers": eng.n_layers - len(drop), "size_mb": round(1926 * (1 - len(drop) / eng.n_layers * 0.86))}
        for s in ("test_a", "test_b"):
            rows = load(s)
            specs = [slot_spec(r)[0] for r in rows]
            vals = [[] for _ in rows]
            t0 = time.time()
            with torch.inference_mode():
                for j in range(max(len(k) for k in specs)):
                    idx = [k for k in range(len(rows)) if j < len(specs[k])]
                    built = [eng.answer_tokens(messages("prod", rows[k])[0]["content"], specs[k][:j + 1],
                                               vals[k] + [False]) for k in idx]
                    hs, _ = eng.forward_many([b[0] for b in built], skip=set(drop))
                    for k, m in zip(idx, eng.slot_margins(hs, [b[1] for b in built])):
                        vals[k].append(float(m[-1]) > 0)
            preds = [{"notify": decide(k, [1 if x else -1 for x in v], len(r.get("rules") or []))}
                     for r, k, v in zip(rows, specs, vals)]
            per = (time.time() - t0) / len(rows)
            res = (score_test_a if s == "test_a" else score)(rows, preds, [per] * len(rows))
            rec[s] = res
            print(f"{name} {s}: {res['correct']}/{res['n']} recall {res['important_recall']} missed {res['missed']} "
                  f"false {res['false_alerts']}" + (f" rules {res['rules_ok']}/{res['rules_n']}" if s == "test_a" else ""),
                  flush=True)
        save_result(rec)


if __name__ == "__main__":
    RESULTS.mkdir(exist_ok=True)
    {"check": cmd_check, "layers": cmd_layers, "units": cmd_units, "evalprune": cmd_evalprune}[sys.argv[1]]()
