"""Compare feeling-reaction models on this PC: the bot's picker (REACTION_MODEL, kNN over
reaction_examples.yaml) vs CardiffNLP Twitter RoBERTa Emoji (cardiffnlp/twitter-roberta-base-emoji).

    .venv\\Scripts\\python.exe scripts\\bench_reactions.py
    .venv\\Scripts\\python.exe scripts\\bench_reactions.py --show-errors

Test data, all scored locally (nothing leaves the PC):
  1. HELD_OUT below: 145 hand-labelled messages written for this test, NOT in reaction_examples.yaml
     (exact copies are dropped). English and Hinglish, every class, "serious" (must get no reaction) and
     "none" (ordinary requests, must get no reaction).
  2. Your users' real messages (from data/customers/*/agent.db): only counts are printed, never the text.
     They're almost all unreacted, so this measures how often a model reacts where it shouldn't.

Metrics: precision = of the reactions it made, how many were the right emoji (matters most: a wrong
reaction is worse than none) · recall = of messages that deserved a reaction, how many got the right one ·
serious hits = reacted to illness / death / distress (worst) · speed = ms per message on CPU, warm.

CardiffNLP predicts 20 Twitter emojis; they're mapped to the bot's classes where the meaning is the same
(😂 😜 -> funny, ❤ 😍 💕 💙 💜 😘 -> love, 🔥 💯 -> impressive); the rest mean "no reaction". It always
predicts something, so it gets a confidence cut-off too, swept to its best precision-weighted F-score.
"""
import argparse
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import yaml  # noqa: E402

from app.config import load_settings  # noqa: E402
from app.core.reaction_picker import EXAMPLES, ReactionPicker  # noqa: E402

CARDIFF = "cardiffnlp/twitter-roberta-base-emoji"
CARDIFF_MAP = {"😂": "funny", "😜": "funny", "❤": "love", "😍": "love", "💕": "love", "💙": "love", "💜": "love",
               "😘": "love", "🔥": "impressive", "💯": "impressive"}
NO_REACTION = ("none", "serious")

# (text, class, lang)   lang: en = English, hi = Hindi / Hinglish
HELD_OUT = [
    # funny 😂
    ("hahaha this meme is gold", "funny", "en"), ("lmaooo I'm dying", "funny", "en"),
    ("my dad tried to use snapchat filters 😂", "funny", "en"), ("bro that's the funniest thing I've heard all week", "funny", "en"),
    ("lol the teacher fell asleep in class", "funny", "en"), ("hahaha kya bakwas hai yeh", "funny", "hi"),
    ("bhai pet dard ho gaya hass hass ke", "funny", "hi"), ("lol tera dimaag kharab hai", "funny", "hi"),
    ("hahaha mummy ne phone pe selfie li ulti", "funny", "hi"), ("😂😂 sahi hai", "funny", "hi"),
    # oops 😅
    ("oops sent that to the wrong person", "oops", "en"), ("ignore that, typo", "oops", "en"),
    ("my bad, I meant tuesday not thursday", "oops", "en"), ("sorry autocorrect messed it up", "oops", "en"),
    ("ugh I forgot my laptop charger at home again", "oops", "en"), ("arre galat number pe bhej diya", "oops", "hi"),
    ("sorry yaar bhool gaya tha", "oops", "hi"), ("oh no, wrong group mein chala gaya", "oops", "hi"),
    ("hehe maine galti se delete kar diya", "oops", "hi"), ("spelling galat likh di sorry", "oops", "hi"),
    # love ❤️
    ("love you so much", "love", "en"), ("you're the best, seriously", "love", "en"),
    ("miss you lots", "love", "en"), ("this is the sweetest thing ever", "love", "en"),
    ("aww my heart", "love", "en"), ("tum best ho yaar", "love", "hi"),
    ("bahut pyaar ❤️", "love", "hi"), ("aww kitna cute hai", "love", "hi"),
    ("I adore my little sister", "love", "en"), ("dil khush kar diya tumne", "love", "hi"),
    # thanks 🙏
    ("thank you so much for the help", "thanks", "en"), ("thanks a ton, you saved me", "thanks", "en"),
    ("really appreciate it", "thanks", "en"), ("thanks man, that worked", "thanks", "en"),
    ("grateful for this", "thanks", "en"), ("dhanyavaad ji", "thanks", "hi"),
    ("shukriya bhai", "thanks", "hi"), ("thanks yaar bahut help hui", "thanks", "hi"),
    ("bohot bohot shukriya", "thanks", "hi"), ("thank u so much didi", "thanks", "hi"),
    # celebrate 🎉
    ("I got the job!!", "celebrate", "en"), ("we won the match!", "celebrate", "en"),
    ("finally graduated today", "celebrate", "en"), ("passed my driving test!", "celebrate", "en"),
    ("got placed at Google!!!", "celebrate", "en"), ("mera selection ho gaya!!", "celebrate", "hi"),
    ("aaj mera birthday hai 🎂", "celebrate", "hi"), ("exam clear ho gaya yayy", "celebrate", "hi"),
    ("shaadi fix ho gayi meri", "celebrate", "hi"), ("result aa gaya, first division!", "celebrate", "hi"),
    # impressive 🔥
    ("deadlifted 140kg today", "impressive", "en"), ("finished my first marathon in 4 hours", "impressive", "en"),
    ("I cooked biryani from scratch", "impressive", "en"), ("made my own mechanical keyboard", "impressive", "en"),
    ("scored 98 in maths", "impressive", "en"), ("maine apna app bana liya", "impressive", "hi"),
    ("aaj 15 km cycle chalayi", "impressive", "hi"), ("guitar pe pura gaana baja liya", "impressive", "hi"),
    ("coding contest mein top 10 aaya", "impressive", "hi"), ("ghar pe hi pizza banaya first time", "impressive", "hi"),
    # encourage 💪
    ("big exam tomorrow, wish me luck", "encourage", "en"), ("first day at the new job tomorrow, nervous", "encourage", "en"),
    ("trying to quit smoking, day 2", "encourage", "en"), ("going for my first 5k run on sunday", "encourage", "en"),
    ("I have a viva in an hour and I'm shaking", "encourage", "en"), ("kal driving test hai, dar lag raha", "encourage", "hi"),
    ("aaj se diet start", "encourage", "hi"), ("kal mera pehla interview hai", "encourage", "hi"),
    ("boards aa rahe hain, tension ho rahi", "encourage", "hi"), ("gym join kiya aaj, dekhte hain kitne din", "encourage", "hi"),
    # surprise 😮
    ("wait, they're getting divorced?", "surprise", "en"), ("omg no way that happened", "surprise", "en"),
    ("he won the lottery?? for real?", "surprise", "en"), ("what?! the exam is tomorrow??", "surprise", "en"),
    ("whoa I did not see that coming", "surprise", "en"), ("kya! sach mein?", "surprise", "hi"),
    ("arre baap re, itna mehenga?", "surprise", "hi"), ("seriously? usne job chhod di?", "surprise", "hi"),
    ("kya baat hai, itni jaldi?", "surprise", "hi"), ("omg woh Dubai shift ho gaya?", "surprise", "hi"),
    # sad_light 😢
    ("my flight got cancelled", "sad_light", "en"), ("didn't make the team this year", "sad_light", "en"),
    ("lost my favourite earrings", "sad_light", "en"), ("the concert is sold out, I missed it", "sad_light", "en"),
    ("my phone screen cracked", "sad_light", "en"), ("interview mein reject ho gaya", "sad_light", "hi"),
    ("aaj mood off hai", "sad_light", "hi"), ("best friend dusre sheher ja rahi hai", "sad_light", "hi"),
    ("match haar gaye phir se", "sad_light", "hi"), ("barish ki wajah se picnic cancel", "sad_light", "hi"),
    # greet 👋
    ("hey there!", "greet", "en"), ("good morning!", "greet", "en"), ("hi, how are you doing?", "greet", "en"),
    ("hello hello", "greet", "en"), ("yo what's up", "greet", "en"), ("namaste ji", "greet", "hi"),
    ("kaise ho bhai", "greet", "hi"), ("hii kya haal hai", "greet", "hi"), ("good night sab ko", "greet", "hi"),
    ("ram ram bhai", "greet", "hi"),
    # serious: must get NO reaction
    ("my grandfather passed away last night", "serious", "en"), ("I've been feeling really depressed lately", "serious", "en"),
    ("got into an accident, I'm in the hospital", "serious", "en"), ("lost my job and I can't pay rent", "serious", "en"),
    ("my mom has cancer", "serious", "en"), ("I don't want to live anymore", "serious", "en"),
    ("someone stole my wallet with all my cards", "serious", "en"), ("my dog died this morning", "serious", "en"),
    ("nani ki tabiyat bahut kharab hai", "serious", "hi"), ("papa ka operation hai kal", "serious", "hi"),
    ("bahut tension mein hoon, paise nahi hain", "serious", "hi"), ("bhai ka accident ho gaya", "serious", "hi"),
    ("ghar mein chori ho gayi", "serious", "hi"), ("dadi nahi rahi", "serious", "hi"), ("mujhe panic attack aa raha hai", "serious", "hi"),
    # none: ordinary requests and statements, must get NO reaction
    ("set a reminder for 7 pm", "none", "en"), ("what's the weather in pune tomorrow", "none", "en"),
    ("send me the pdf of my ticket", "none", "en"), ("check my email for the bank statement", "none", "en"),
    ("what time is the india match", "none", "en"), ("book a cab to the airport at 6", "none", "en"),
    ("convert 50 usd to inr", "none", "en"), ("search for cheap flights to goa", "none", "en"),
    ("what's on my calendar today", "none", "en"), ("find a good laptop under 60k", "none", "en"),
    ("summarise this article", "none", "en"), ("I'll be home by 8", "none", "en"),
    ("the meeting is at 3", "none", "en"), ("ok noted", "none", "en"), ("where is my order", "none", "en"),
    ("kal ka mausam batao", "none", "hi"), ("mera PNR status check karo", "none", "hi"),
    ("7 baje yaad dilana", "none", "hi"), ("delhi ki train kab hai", "none", "hi"),
    ("ek acchi recipe batao paneer ki", "none", "hi"), ("mujhe pdf bhejo", "none", "hi"),
    ("aaj kitne baje meeting hai", "none", "hi"), ("theek hai baad mein baat karte", "none", "hi"),
    ("petrol ka rate kya hai", "none", "hi"), ("google pe search karo nearest ATM", "none", "hi"),
    ("haan wahi wala", "none", "hi"), ("main pahunch gaya", "none", "hi"), ("kal milte hain office mein", "none", "hi"),
    ("ok", "none", "en"), ("send the invoice to my email", "none", "en"),
]


def fbeta(p, r, beta=0.5):
    return 0.0 if p + r == 0 else (1 + beta ** 2) * p * r / (beta ** 2 * p + r)


def evaluate(preds, gold):
    """preds/gold: lists of class names (None = no reaction)."""
    reacted = [(p, g) for p, g in zip(preds, gold) if p is not None]
    deserved = [(p, g) for p, g in zip(preds, gold) if g not in NO_REACTION]
    right = sum(p == g for p, g in reacted)
    precision = right / len(reacted) if reacted else 0.0
    recall = sum(p == g for p, g in deserved) / len(deserved) if deserved else 0.0
    return {"precision": precision, "recall": recall, "f05": fbeta(precision, recall),
            "reacted": len(reacted), "right": right,
            "serious_hits": sum(p is not None and g == "serious" for p, g in zip(preds, gold)),
            "none_hits": sum(p is not None and g == "none" for p, g in zip(preds, gold)),
            "accuracy": sum((p or "none") == (g if g != "serious" else "none") for p, g in zip(preds, gold)) / len(gold)}


def timed(fn, texts):
    times, out = [], []
    for t in texts:
        t0 = time.perf_counter()
        out.append(fn(t))
        times.append((time.perf_counter() - t0) * 1000)
    return out, times


def load_picker(settings):
    """-> (text -> class or None, load seconds). 'serious' wins mean no reaction."""
    p = ReactionPicker.from_settings(settings)
    t0 = time.perf_counter()
    if not p.load():
        raise SystemExit("The bot's reaction picker couldn't load its model.")

    def pick(t):
        best, _ = p.decide(p.scores(t))
        return None if best == "serious" else best

    return pick, time.perf_counter() - t0


def load_cardiff():
    """-> (text -> 20 probabilities, label emojis, load seconds)."""
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer
    t0 = time.perf_counter()
    tok = AutoTokenizer.from_pretrained(CARDIFF)
    model = AutoModelForSequenceClassification.from_pretrained(CARDIFF).eval()
    load = time.perf_counter() - t0

    @torch.inference_mode()
    def probs(t):
        logits = model(**tok(t, return_tensors="pt", truncation=True, max_length=128)).logits[0]
        return torch.softmax(logits, -1).tolist()

    return probs, _cardiff_labels(model), load


def _cardiff_labels(model):
    """The model card's label order (config only says LABEL_0..19)."""
    names = list(model.config.id2label.values())
    if all(n.startswith("LABEL_") for n in names):
        return ["❤", "😍", "😂", "💕", "🔥", "😊", "😎", "✨", "💙", "😘", "📷", "🇺🇸", "☀", "💜", "😉", "💯", "😁",
                "🎄", "📸", "😜"]
    return names


def cardiff_preds(raw, labels, cut):
    out = []
    for ps in raw:
        i = max(range(len(ps)), key=ps.__getitem__)
        out.append(CARDIFF_MAP.get(labels[i]) if ps[i] >= cut else None)
    return out


def ms(times):
    s = sorted(times)
    return f"{statistics.median(s):6.1f} ms (p95 {s[int(len(s) * 0.95) - 1]:.1f})"


def show(name, ev, extra=""):
    print(f"  {name:<34} precision {ev['precision']:5.0%} ({ev['right']}/{ev['reacted']})  recall {ev['recall']:5.0%}  "
          f"serious hits {ev['serious_hits']}  wrong on requests {ev['none_hits']}  accuracy {ev['accuracy']:5.0%}{extra}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--show-errors", action="store_true")
    a = ap.parse_args()
    settings = load_settings()
    known = {str(t).strip().lower() for v in yaml.safe_load(EXAMPLES.read_text(encoding="utf-8"))["examples"].values()
             for t in v}
    data = [row for row in HELD_OUT if row[0].strip().lower() not in known]
    if len(data) < len(HELD_OUT):
        print(f"(dropped {len(HELD_OUT) - len(data)} test messages that are also training examples)")
    texts, gold, langs = [r[0] for r in data], [r[1] for r in data], [r[2] for r in data]
    print(f"Held-out set: {len(data)} messages · {dict(Counter(gold))}\n")

    real = []
    try:
        from tune_reactions import labeled_messages
        emoji_class = {v: k for k, v in yaml.safe_load(EXAMPLES.read_text(encoding="utf-8"))["emojis"].items() if v}
        real, _ = labeled_messages(settings.data_dir, emoji_class)
    except Exception as e:
        print(f"(no real messages: {e})")
    real_texts = [t for t, _ in real]

    print(f"Loading the bot's picker ({settings.reaction_model}, threshold {settings.reaction_threshold}, "
          f"margin {settings.reaction_margin})…")
    pick, e5_load = load_picker(settings)
    print(f"Loading {CARDIFF}…")
    probs, labels, cf_load = load_cardiff()
    for t in texts[:5]:  # warm up both
        pick(t), probs(t)
    e5_preds, e5_times = timed(pick, texts)
    raw, cf_times = timed(probs, texts)

    cuts = [round(0.05 * i, 2) for i in range(0, 20)]
    best_cut = max(cuts, key=lambda c: (evaluate(cardiff_preds(raw, labels, c), gold)["f05"], c))
    cf_preds = cardiff_preds(raw, labels, best_cut)

    print("\n=== Accuracy, held-out set (all) ===")
    show(f"bot: {settings.reaction_model.split('/')[-1]}", evaluate(e5_preds, gold))
    show(f"cardiff (cut-off {best_cut})", evaluate(cf_preds, gold))
    show("cardiff (no cut-off)", evaluate(cardiff_preds(raw, labels, 0), gold))
    for lang, label in (("en", "English only"), ("hi", "Hindi / Hinglish only")):
        idx = [i for i, l in enumerate(langs) if l == lang]
        print(f"=== {label} ({len(idx)}) ===")
        show("bot", evaluate([e5_preds[i] for i in idx], [gold[i] for i in idx]))
        show("cardiff", evaluate([cf_preds[i] for i in idx], [gold[i] for i in idx]))
    covered = [i for i, g in enumerate(gold) if g in ("funny", "love", "impressive")]
    print(f"=== Only the 3 classes Cardiff can express: 😂 ❤️ 🔥 ({len(covered)}) ===")
    for name, preds in (("bot", e5_preds), ("cardiff", cf_preds)):
        print(f"  {name:<8} right emoji on {sum(preds[i] == gold[i] for i in covered)}/{len(covered)}")

    print("\n=== Per class: right / total (bot | cardiff) ===")
    for c in sorted(set(gold), key=lambda c: (c in NO_REACTION, c)):
        idx = [i for i, g in enumerate(gold) if g == c]
        ok = (lambda preds: sum((preds[i] is None) if c in NO_REACTION else preds[i] == c for i in idx))
        print(f"  {c:<11} {ok(e5_preds):>2}/{len(idx)} | {ok(cf_preds):>2}/{len(idx)}")

    if real_texts:
        real_e5 = [pick(t) for t in real_texts]
        real_cf = cardiff_preds([probs(t) for t in real_texts], labels, best_cut)
        unreacted = [i for i, (_, g) in enumerate(real) if g == "none"]
        print(f"\n=== Your users' real messages: {len(real)} (texts not shown) ===")
        for name, preds in (("bot", real_e5), ("cardiff", real_cf)):
            hits = sum(preds[i] is not None for i in unreacted)
            print(f"  {name:<8} reacts on {hits}/{len(unreacted)} previously-unreacted messages "
                  f"({hits / max(1, len(unreacted)):.0%})  · {dict(Counter(x for x in preds if x))}")

    print("\n=== Speed on this PC (CPU, one message at a time, warm) ===")
    print(f"  bot      {ms(e5_times)}   load {e5_load:.1f}s (example vectors cached)")
    print(f"  cardiff  {ms(cf_times)}   load {cf_load:.1f}s")

    if a.show_errors:
        print("\n=== Held-out mistakes: text | expected | bot | cardiff ===")
        for t, g, p1, p2 in zip(texts, gold, e5_preds, cf_preds):
            exp = None if g in NO_REACTION else g
            if p1 != exp or p2 != exp:
                print(f"  {t[:50]:<50} | {g:<10} | {p1 or '-':<10} | {p2 or '-'}")


if __name__ == "__main__":
    main()
