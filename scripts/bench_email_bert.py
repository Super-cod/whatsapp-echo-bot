"""Try Mouli36/email-intent-priority-bert as the email filter, on the same 20 labelled emails as
scripts/bench_email_sort.py.

The model (DistilBERT trained on Enron mail with rule-made labels) predicts an intent (Meeting Request,
Action Required, Info Sharing, Follow-up, Approval Request, Complaint) and a priority (High, Medium, Low).
It has no idea of placements, junk or the user's own rules, so it's mapped to "show it" like this:
    intent in {Action Required, Meeting Request, Approval Request}  OR  priority == High
The repo ships only weights (no config or code); the heads are rebuilt from the weight shapes, and the
activation is picked by the README's own example.

    .venv\\Scripts\\python.exe scripts\\bench_email_bert.py
"""
import json
import statistics
import time

import _bootstrap  # noqa: F401
from bench_email_sort import CASES

REPO = "Mouli36/email-intent-priority-bert"
SHOW_INTENTS = {"Action Required", "Meeting Request", "Approval Request"}


def build(act_name: str):
    import torch
    from huggingface_hub import hf_hub_download
    from safetensors.torch import load_file
    from transformers import AutoTokenizer, DistilBertConfig, DistilBertModel

    labels = json.load(open(hf_hub_download(REPO, "label_maps.json"), encoding="utf-8"))
    state = load_file(hf_hub_download(REPO, "best_model.safetensors"))
    act = {"relu": torch.nn.ReLU, "gelu": torch.nn.GELU}[act_name]

    def head(prefix):
        dims = [state[f"{prefix}.{i}.weight"].shape for i in (0, 3, 6)]
        return torch.nn.Sequential(torch.nn.Linear(dims[0][1], dims[0][0]), act(), torch.nn.Dropout(0.0),
                                   torch.nn.Linear(dims[1][1], dims[1][0]), act(), torch.nn.Dropout(0.0),
                                   torch.nn.Linear(dims[2][1], dims[2][0]))

    class Model(torch.nn.Module):
        def __init__(self):
            super().__init__()
            self.bert = DistilBertModel(DistilBertConfig())  # distilbert-base-uncased shape
            self.intent_head = head("intent_head")
            self.priority_head = head("priority_head")

        def forward(self, **kw):
            cls = self.bert(**kw).last_hidden_state[:, 0]
            return self.intent_head(cls), self.priority_head(cls)

    model = Model()
    missing, unexpected = model.load_state_dict(state, strict=False)
    if [k for k in missing if "position_ids" not in k] or unexpected:
        raise SystemExit(f"weights don't fit: missing {missing[:5]} unexpected {unexpected[:5]}")
    model.eval()
    tok = AutoTokenizer.from_pretrained(REPO)

    @torch.inference_mode()
    def predict(subject, body):
        enc = tok(f"{subject} {body}", return_tensors="pt", truncation=True, max_length=256)
        i, p = model(**enc)
        return labels["intent"][str(int(i.argmax()))], labels["priority"][str(int(p.argmax()))]

    return predict


def main():
    t0 = time.perf_counter()
    predict = None
    for act in ("relu", "gelu"):
        candidate = build(act)
        got = candidate("URGENT Please sign the contract by EOD today",
                        "This is time-sensitive. Please review and sign immediately.")
        print(f"{act}: README example -> {got}")
        if got == ("Action Required", "High") and predict is None:
            predict, chosen = candidate, act
    if predict is None:
        predict, chosen = candidate, "gelu"
        print("Neither activation reproduces the README example; results may be off.")
    load = time.perf_counter() - t0
    print(f"using {chosen}\n")

    for c in CASES[:3]:
        predict(c[2], c[3])  # warm up
    ok, missed, false, times = 0, [], [], []
    print(f"{'id':<4} {'expected':<9} {'intent':<17} {'priority':<8} shown")
    for c in CASES:
        t = time.perf_counter()
        intent, prio = predict(c[2], c[3])
        times.append((time.perf_counter() - t) * 1000)
        shown = intent in SHOW_INTENTS or prio == "High"
        ok += shown == c[4]
        (missed if c[4] and not shown else false if shown and not c[4] else []).append(c[0])
        print(f"{c[0]:<4} {'show' if c[4] else 'skip':<9} {intent:<17} {prio:<8} {'yes' if shown else 'no'}")
    print(f"\ncorrect {ok}/{len(CASES)}  missed {missed}  false {false}")
    print(f"speed: {statistics.median(times):.0f} ms/email median on CPU "
          f"(~{60000 / statistics.mean(times):.0f} emails/min), load {load:.1f}s")


if __name__ == "__main__":
    main()
