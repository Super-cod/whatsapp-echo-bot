"""Benchmark a trained student checkpoint on THIS machine (CPU by default): test_a, test_b (+ val), latency,
peak RAM. Uses the val-tuned thresholds saved with the checkpoint -- nothing is re-tuned here.

    .venv/Scripts/python.exe bench_student.py runs/enc_minilm_gt [--threads 4] [--device cpu]
"""
import argparse
import json
import time
from pathlib import Path

import torch

from common import ResourceMonitor, load, save_result, score, score_test_a
from train_encoder import Filter, Student


def load_student(ckpt: Path, device="cpu"):
    from transformers import AutoTokenizer
    cfg = json.loads((ckpt / "config.json").read_text())
    model = Student(cfg["base"])
    sd = torch.load(ckpt / ("model_fp16.pt" if (ckpt / "model_fp16.pt").exists() else "model.pt"), map_location="cpu")
    model.load_state_dict({k: v.float() for k, v in sd.items()})
    tok = AutoTokenizer.from_pretrained(ckpt)
    return Filter(model.to(device).eval(), tok, cfg["maxlen"], device, cfg["thresholds"]), cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("ckpt")
    ap.add_argument("--device", default="cpu")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--sets", nargs="+", default=["test_a", "test_b", "val"])
    a = ap.parse_args()
    torch.set_num_threads(a.threads)
    t0 = time.perf_counter()
    f, cfg = load_student(Path(a.ckpt), a.device)
    load_s = time.perf_counter() - t0
    for r in load("test_a")[:3]:
        f.probs(r)  # warm-up
    params = sum(p.numel() for p in f.m.parameters())
    rec = {"kind": "student-local", "name": f"student:{cfg['name']}@{a.device}x{a.threads}", "base": cfg["base"],
           "params_m": round(params / 1e6, 1), "size_mb": round(params * 2 / 2**20), "load_s": round(load_s, 1),
           "thresholds": cfg["thresholds"]}
    with ResourceMonitor(procs=(), self_rss=True) as mon:
        for s in a.sets:
            rows = load(s)
            preds, times = [], []
            for r in rows:
                t = time.perf_counter()
                p = f.probs(r)
                preds.append({"notify": f.decide(p)})
                times.append(time.perf_counter() - t)
            res = score_test_a(rows, preds, times) if s == "test_a" else score(rows, preds, times)
            rec[s] = res
            print(f"{s}: {res['correct']}/{res['n']} recall {res['important_recall']} missed {res['missed']} "
                  f"false {res['false_alerts']} p50 {res['lat_p50_ms']}ms p95 {res['lat_p95_ms']}ms"
                  + (f" rules {res['rules_ok']}/{res['rules_n']}" if s == "test_a" else ""), flush=True)
    rec.update(mon.report())
    print(json.dumps({k: v for k, v in rec.items() if k not in a.sets}))
    save_result(rec)


if __name__ == "__main__":
    main()
