"""Label the training emails with the teacher (llama3.2:3b, production prompt) -> data/train_teacher.jsonl.

This is what distillation would look like on real, unlabelled mail: the student only ever sees the teacher's
answers (job / todo / junk / rN). Resumable: already-labelled ids are skipped.

    ../../.venv/Scripts/python.exe label_teacher.py --model llama3.2:3b
"""
import argparse
import json
import re

from common import DATA, load
from eval_ollama import Ollama, messages


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="llama3.2:3b")
    ap.add_argument("--split", default="train")
    a = ap.parse_args()
    out = DATA / f"{a.split}_teacher.jsonl"
    done = {json.loads(l)["id"] for l in open(out, encoding="utf-8")} if out.exists() else set()
    llm = Ollama(a.model)
    rows = [r for r in load(a.split) if r["id"] not in done]
    with open(out, "a", encoding="utf-8") as f:
        for k, r in enumerate(rows):
            try:
                text = llm.chat(messages("prod", r))["message"]["content"]
                d = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
            except Exception:
                continue
            yes = lambda v: v is True or (isinstance(v, str) and v.lower() in ("true", "yes"))  # noqa: E731
            rec = {"id": r["id"], "job": yes(d.get("job")), "todo": yes(d.get("todo")), "junk": yes(d.get("junk")),
                   "rules_hit": {str(i): yes(d.get(f"r{i + 1}")) for i in range(len(r.get("rules") or []))}}
            f.write(json.dumps(rec) + "\n")
            if k % 100 == 0:
                print(k, len(rows), flush=True)
                f.flush()


if __name__ == "__main__":
    main()
