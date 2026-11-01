"""Checks a reply in code before it's sent, instead of trusting the prompt alone.

- leaks:   internal words (litellm, sandbox, tracebacks, rate limits) never reach the user
- numbers: a price / rate / percentage must come from a tool result in this task or from what the user said
- actions: "reminder set", "email sent", "applied" need the tool that does it to have succeeded in this task
Problems get one rewrite round, with the model told exactly what to fix.

Before the turn, flight_number_note() catches "6E935" typed when their saved details say "6E953".
"""
import re

LEAK_RE = re.compile(
    r"litellm|sandbox|traceback|exception|rate[- ]?limit|status code|\b(?:error|http)\s?(?:429|5\d\d)\b|\b(?:429|5\d\d)\s?error|api key|"
    r"internal error|tool (?:call|error|failed)|(?:search|browser|my) tool|model returned", re.I)

_NUM = r"(\d[\d,]*(?:\.\d+)?)"
MONEY_RE = re.compile(rf"(?:₹|\brs\.?\s?|\binr\s?|\$|\busd\s?|€|£)\s?{_NUM}"
                      rf"|{_NUM}\s?(?:%|\s?(?:rupees|rs\b|inr\b|dollars|usd\b|lakh|crore|per cent|percent))", re.I)
ANY_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")

# (claim in the reply, tools that must have succeeded this task for it to be true)
ACTION_CLAIMS = [
    (re.compile(r"reminder\b.{0,40}\b(?:is set|set for|set\b|added|laga|kar diya|lag gaya)|\bi'?ll remind you|"
                r"will remind you|yaad dila (?:dunga|dungi|denge)", re.I), {"set_reminder"}),
    (re.compile(r"\b(?:e-?mail|mail)\b.{0,30}\b(?:sent|bhej (?:diya|di))|\bsent (?:the|your|an?) (?:e-?mail|mail)", re.I),
     {"gmail_send"}),
    (re.compile(r"\b(?:added|put|saved)\b.{0,30}\bcalendar|calendar\b.{0,30}\b(?:added|daal diya)", re.I),
     {"calendar_create", "calendar_update"}),
    (re.compile(r"\b(?:i'?ve |i have |successfully )?applied\b|application (?:is )?(?:submitted|sent)|"
                r"apply kar (?:diya|di)", re.I), {"browser_click", "browser_type", "browser_press"}),
    (re.compile(r"\b(?:added|saved|noted)\b.{0,30}\b(?:to-?do|task|note|list)|"
                r"\b(?:to-?do|list)\b.{0,25}\b(?:bana (?:diya|di)|created|is ready)|\bbana (?:diya|di)\b.{0,15}\b(?:to-?do|list)",
                re.I),
     {"tasks_add", "tasks_complete", "save_note"}),
    (re.compile(r"\b(?:sent|bhej (?:diya|di))\b.{0,25}\b(?:file|ticket|pdf|document|photo)", re.I),
     {"send_file", "gmail_send"}),
]

AIRLINES = {"6E", "AI", "UK", "SG", "QP", "IX", "I5", "G8", "S5", "9I", "EK", "QR", "EY", "SQ", "LH", "BA", "TG", "FZ"}
FLIGHT_RE = re.compile(r"\b([A-Z0-9]{2})\s?-?(\d{2,4})\b", re.I)
_PAST = ("Summary of earlier conversation:", "Possibly relevant past exchanges:")


def _content(m) -> str:
    c = m.get("content")
    if isinstance(c, list):
        return " ".join(p.get("text", "") for p in c if isinstance(p, dict))
    return c or ""


def _floats(text: str) -> set[float]:
    out = set()
    for n in ANY_NUM_RE.findall(text):
        try:
            out.add(round(float(n.replace(",", "")), 2))
        except ValueError:
            pass
    return out


def _evidence(messages: list[dict]) -> str:
    """What a reply may take numbers from: this task's tool results, what the user said, and the saved
    facts. Not old assistant replies or past-chat summaries, which is where made-up numbers live on."""
    parts = []
    for m in messages:
        text = _content(m)
        if m["role"] == "system":
            for marker in _PAST:
                text = text.split(marker, 1)[0]
            parts.append(text)
        elif m["role"] in ("tool", "user"):
            parts.append(text)
    return "\n".join(parts)


def _succeeded(messages: list[dict]) -> set[str]:
    return {m.get("name") for m in messages
            if m["role"] == "tool" and not re.search(r"^(?:<[^>]*>)?\s*(?:Error|Not sent|Cancelled)", _content(m).strip())}


def check(text: str, messages: list[dict]) -> list[str]:
    """Problems with this draft reply (empty if it's fine to send)."""
    problems = []
    leaks = sorted({m.group(0).lower() for m in LEAK_RE.finditer(text)})
    if leaks:
        problems.append(f"It mentions internal details ({', '.join(leaks)}). Never mention tools, models, errors, "
                        "sandboxes or rate limits: say plainly what you couldn't check and give the official link.")

    known = _floats(_evidence(messages))
    unsourced = []
    for m in MONEY_RE.finditer(text):
        raw = m.group(1) or m.group(2)
        try:
            value = round(float(raw.replace(",", "")), 2)
        except ValueError:
            continue
        if value not in known:
            unsourced.append(m.group(0).strip())
    if unsourced:
        problems.append(f"These amounts aren't in any tool result from this turn: {', '.join(unsourced[:5])}. "
                        "If they're live (prices, rates, scores, status), check them with a tool now or remove them "
                        "and say you couldn't check; never estimate or reuse old numbers. Stable general knowledge "
                        "can stay.")

    done = _succeeded(messages)
    for sentence in re.split(r"(?<=[.!\n])\s+", text):
        if sentence.rstrip().endswith("?"):
            continue  # an offer or a question, not a claim
        for pattern, tools in ACTION_CLAIMS:
            if pattern.search(sentence) and not (tools & done):
                problems.append(f"It says {pattern.search(sentence).group(0)!r}, but no tool did that in this "
                                "turn. Do it with the tool now, or don't claim it.")
                break
    return problems


def fix_note(problems: list[str]) -> str:
    return ("[Check before sending. Your draft reply has problems:\n- " + "\n- ".join(problems)
            + "\nFix them (use tools if needed), then send only the corrected reply. Don't mention this check.]")


def _flights(text: str) -> set[str]:
    return {code.upper() + digits for code, digits in FLIGHT_RE.findall(text) if code.upper() in AIRLINES}


def _close(a: str, b: str) -> bool:
    """Same airline, and the digits are a swap / one-character slip of each other."""
    if a[:2] != b[:2] or a == b:
        return False
    x, y = a[2:], b[2:]
    if sorted(x) == sorted(y):
        return True
    if len(x) == len(y):
        return sum(p != q for p, q in zip(x, y)) == 1
    return False


def flight_number_note(typed: str, saved: str) -> str | None:
    """If they typed a flight number that's a near-miss of one in their saved details, say so."""
    mine = _flights(typed)
    if not mine:
        return None
    known = _flights(saved)
    for f in mine - known:
        near = sorted(k for k in known if _close(f, k))
        if near:
            return (f"Check: they wrote {f}, but their saved details show {near[0]}. Before checking anything, "
                    f"ask in one short line which one they mean.")
    return None
