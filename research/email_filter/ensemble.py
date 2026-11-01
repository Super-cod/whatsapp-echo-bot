"""Average the probabilities of several trained students (e.g. MiniLM seeds 0/1/2). Thresholds are re-tuned
on VAL for the averaged probabilities (min recall 1.0), then test_a / test_b are scored once.

    python ensemble.py runs/enc_minilm_gt runs/enc_minilm_gt_s1 runs/enc_minilm_gt_s2 --name minilm_x3
"""
import argparse
import time
from pathlib import Path

import torch

from bench_student import load_student
from common import load, save_result, score, score_test_a
from train_encoder import tune_thresholds


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ckpts", nargs="+")
    ap.add_argument("--name", required=True)
    ap.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    a = ap.parse_args()
    fs = [load_student(Path(c), a.device)[0] for c in a.ckpts]

    def probs(r):
        ps = [f.probs(r) for f in fs]
        n = len(ps)
        return {"job": sum(p["job"] for p in ps) / n, "todo": sum(p["todo"] for p in ps) / n,
                "junk": sum(p["junk"] for p in ps) / n,
                "rules": [sum(p["rules"][i] for p in ps) / n for i in range(len(ps[0]["rules"]))]}

    val = load("val")
    th, vs = tune_thresholds(fs[0], val, [probs(r) for r in val], 1.0)
    print("val-tuned", th, "val acc", vs["accuracy"], "recall", vs["important_recall"])
    params = sum(sum(p.numel() for p in f.m.parameters()) for f in fs)
    rec = {"kind": "ensemble", "name": f"ens:{a.name}", "members": a.ckpts, "params_m": round(params / 1e6, 1),
           "size_mb": round(params * 2 / 2**20), "thresholds": th, "val": vs}
    for s in ("test_a", "test_b"):
        rows = load(s)
        preds, times = [], []
        for r in rows:
            t = time.perf_counter()
            preds.append({"notify": fs[0].decide(probs(r), th)})
            times.append(time.perf_counter() - t)
        res = (score_test_a if s == "test_a" else score)(rows, preds, times)
        rec[s] = res
        print(f"{s}: {res['correct']}/{res['n']} recall {res['important_recall']} missed {res['missed']} "
              f"false {res['false_alerts']}" + (f" rules {res['rules_ok']}/{res['rules_n']}" if s == "test_a" else ""))
    save_result(rec)


if __name__ == "__main__":
    main()
