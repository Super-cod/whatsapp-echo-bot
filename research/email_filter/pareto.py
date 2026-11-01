"""Read results/leaderboard.jsonl and print the comparison table + Pareto frontier.

Objectives: maximise important-email recall (test_a + test_b pooled), then accuracy; minimise p50 latency and
size. A config is on the frontier if no other config is at least as good on all four and better on one.
Selection for deployment (in order): recall >= baseline recall, then fewest false alerts per latency.

    python pareto.py [--md results/summary.md]
"""
import argparse
import json

from common import RESULTS


def pooled(rec, dev=None):
    src = rec.get(dev) if dev else rec
    if not src or "test_a" not in src or "test_b" not in src:
        return None
    a, b = src["test_a"], src["test_b"]
    fn = a["fn"] + b["fn"]
    fp = a["fp"] + b["fp"]
    n = a["n"] + b["n"]
    correct = a["correct"] + b["correct"]
    return {"name": rec["name"] + (f"@{dev}" if dev else ""), "fn": fn, "fp": fp, "acc": round(correct / n, 4),
            "a": f"{a['correct']}/{a['n']}", "a_rules": f"{a.get('rules_ok')}/{a.get('rules_n')}",
            "b": f"{b['correct']}/{b['n']}", "b_fn": b["fn"], "a_fn": a["fn"], "val_acc": (src.get("val") or {}).get("accuracy"),
            "val_fn": (src.get("val") or {}).get("fn"),
            "p50": b["lat_p50_ms"], "p95": b["lat_p95_ms"], "size_mb": rec.get("size_mb"),
            "vram": src.get("peak_vram_mb", rec.get("peak_vram_mb")), "rss": src.get("peak_rss_mb", rec.get("peak_rss_mb"))}


def frontier(rows):
    def dom(x, y):  # x dominates y
        ge = x["fn"] <= y["fn"] and x["acc"] >= y["acc"] and x["p50"] <= y["p50"] and (x["size_mb"] or 1e9) <= (y["size_mb"] or 1e9)
        gt = x["fn"] < y["fn"] or x["acc"] > y["acc"] or x["p50"] < y["p50"] or (x["size_mb"] or 1e9) < (y["size_mb"] or 1e9)
        return ge and gt
    return [r for r in rows if not any(dom(o, r) for o in rows if o is not r)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--md")
    a = ap.parse_args()
    recs = [json.loads(l) for l in open(RESULTS / "leaderboard.jsonl", encoding="utf-8")]
    latest = {}
    for r in recs:
        for dev in (["cuda", "cpu"] if r.get("kind") == "encoder" else [None]):
            p = pooled(r, dev)
            if p:
                latest[p["name"]] = p
    rows = sorted(latest.values(), key=lambda r: (r["fn"], -r["acc"], r["p50"]))
    front = {r["name"] for r in frontier(rows)}
    hdr = "| config | missed (A+B) | false (A+B) | acc A+B | test_a | rules A | test_b | val acc | p50 ms | p95 ms | size MB | VRAM MB | RSS MB | Pareto |"
    lines = [hdr, "|" + "---|" * 14]
    for r in rows:
        lines.append(f"| {r['name']} | {r['fn']} ({r['a_fn']}+{r['b_fn']}) | {r['fp']} | {r['acc']} | {r['a']} | {r['a_rules']} | "
                     f"{r['b']} | {r['val_acc']} | {r['p50']} | {r['p95']} | {r['size_mb']} | {r['vram']} | {r['rss']} | "
                     f"{'★' if r['name'] in front else ''} |")
    text = "\n".join(lines)
    print(text)
    if a.md:
        open(a.md, "w", encoding="utf-8").write(text + "\n")


if __name__ == "__main__":
    main()
