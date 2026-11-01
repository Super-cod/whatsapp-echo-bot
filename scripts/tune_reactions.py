"""Tune REACTION_THRESHOLD / REACTION_MARGIN for the local feeling-reaction picker.

Builds a labeled set from your own data (locally, nothing leaves the PC):
  - messages the old model-chosen reactions went on (react_to_message in tool_logs) -> that emoji's class
  - user messages that got no reaction                                               -> none
then scores every message once and sweeps thresholds around REACTION_THRESHOLD and margins 0-0.08.

    python scripts/tune_reactions.py                 # aggregates only
    python scripts/tune_reactions.py --show-errors   # also list misclassified messages (at your current settings)

Precision on reacting matters most: a wrong reaction is worse than a missed one.
"""
import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import load_settings  # noqa: E402
from app.core.gateway import NO_WORDS, YES_WORDS  # noqa: E402
from app.core.reaction_picker import ReactionPicker, should_skip  # noqa: E402

MARGINS = [0.0, 0.01, 0.02, 0.03, 0.05, 0.08]


def thresholds(current: float) -> list[float]:
    """Around the current setting: scores sit in very different ranges per model (e5: ~0.8-0.97)."""
    return [round(current + 0.01 * i, 2) for i in range(-6, 7) if 0 < current + 0.01 * i < 1]
# Old model reactions that mean the same as a class here (others, e.g. 👀 / 👍, are skipped).
ALIASES = {"🤣": "funny", "😆": "funny", "❤": "love", "🥰": "love", "😍": "love", "🙌": "celebrate", "🥳": "celebrate",
           "👏": "impressive", "😯": "surprise", "😲": "surprise", "🤯": "surprise", "😞": "sad_light", "😔": "sad_light"}
REPLY_PREFIX = re.compile(r'^\[Replying to: ".*?"\]\s*', re.S)


def labeled_messages(data_dir: Path, emoji_class: dict[str, str]):
    rows, skipped_emoji = [], {}
    for db_path in sorted((data_dir / "customers").glob("*/agent.db")):
        db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        reacted = {}
        for r in db.execute("SELECT task_id, args_json, result_json FROM tool_logs WHERE tool = 'react_to_message' AND ok = 1"):
            if "Reacted " not in (r["result_json"] or ""):
                continue  # refused by the old budget: never actually shown
            emoji = (json.loads(r["args_json"] or "{}").get("emoji") or "").strip()
            cls = emoji_class.get(emoji) or ALIASES.get(emoji) or ALIASES.get(emoji.replace("️", ""))
            if cls:
                reacted[r["task_id"]] = cls
            else:
                skipped_emoji[emoji] = skipped_emoji.get(emoji, 0) + 1
        for t in db.execute("SELECT id, goal FROM tasks"):
            text = REPLY_PREFIX.sub("", t["goal"] or "").strip()
            if not text or text[0] in "[(" or should_skip(text, yes_no_words=YES_WORDS | NO_WORDS):
                continue
            rows.append((text, reacted.get(t["id"], "none")))
        db.close()
    return rows, skipped_emoji


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--show-errors", action="store_true", help="list misclassified messages (contains chat text)")
    args = ap.parse_args()

    s = load_settings()
    picker = ReactionPicker.from_settings(s)
    if not picker.load():
        sys.exit("Couldn't load the embedding model (see the warning above).")
    emoji_class = {e: c for c, e in picker.emojis.items() if e}
    emoji_class.update({e.replace("️", ""): c for e, c in list(emoji_class.items())})
    data, skipped = labeled_messages(s.data_dir, emoji_class)
    if not data:
        sys.exit("No messages to evaluate yet.")
    feeling = [d for d in data if d[1] != "none"]
    print(f"{len(data)} messages: {len(feeling)} with a past feeling reaction, {len(data) - len(feeling)} without.")
    if skipped:
        print(f"Skipped past reactions with no matching class: {sum(skipped.values())} ({' '.join(skipped)})")
    if len(feeling) < 20:
        print("Note: few labeled reactions, so precision/recall below are rough.")

    scored = [(text, label, picker.scores(text)) for text, label in data]
    print(f"\n{'thresh':>6} {'margin':>6} {'precision':>9} {'recall':>7} {'react %':>8} {'reacted':>7} {'wrong':>5}")
    for th in thresholds(s.reaction_threshold):
        for mg in MARGINS:
            reacted = correct = 0
            for _, label, sc in scored:
                pred, _ = picker.decide(sc, th, mg)
                if pred:
                    reacted += 1
                    correct += pred == label
            precision = correct / reacted if reacted else float("nan")
            recall = (sum(1 for _, label, sc in scored if label != "none" and picker.decide(sc, th, mg)[0] == label)
                      / len(feeling)) if feeling else float("nan")
            mark = "  <- current" if (th, mg) == (round(s.reaction_threshold, 2), round(s.reaction_margin, 2)) else ""
            print(f"{th:>6.2f} {mg:>6.2f} {precision:>9.2f} {recall:>7.2f} {100 * reacted / len(scored):>7.1f}% "
                  f"{reacted:>7} {reacted - correct:>5}{mark}")

    if args.show_errors:
        print(f"\nMisclassified at threshold {s.reaction_threshold} / margin {s.reaction_margin}:")
        for text, label, sc in scored:
            pred, why = picker.decide(sc)
            if (pred or "none") != label and (pred or label != "none"):
                top = ", ".join(f"{k} {v:.2f}" for k, v in sorted(sc.items(), key=lambda kv: -kv[1])[:3])
                print(f"- want {label:<10} got {pred or 'none':<10} ({why}; {top}): {text[:100]!r}")


if __name__ == "__main__":
    main()
