"""Live flight status by flight number, read from FlightAware in the user's own (sandboxed) browser.

Airline PNR pages usually block automated browsers; flight status by number is public.
FlightAware builds its page with JavaScript, so this uses the real browser, not a plain page fetch.
"""
import re

from app.browser.manager import BrowserError
from app.tools.base import Tool

# IATA airline code -> ICAO code that FlightAware uses in its URLs.
ICAO = {"6E": "IGO", "AI": "AIC", "QP": "AKJ", "SG": "SEJ", "IX": "AXB", "UK": "VTI", "I5": "IAD", "G8": "GOW",
        "EK": "UAE", "QR": "QTR", "EY": "ETD", "SQ": "SIA", "LH": "DLH", "BA": "BAW", "AF": "AFR", "KL": "KLM",
        "TK": "THY", "UA": "UAL", "AA": "AAL", "DL": "DAL", "FZ": "FDB", "G9": "ABY", "WY": "OMA", "SV": "SVA"}

_KEEP = re.compile(r"(?i)scheduled|departed|departing|arrived|arriving|landed|en route|on time|delay|cancel|"
                   r"estimated|gate|terminal|baggage|\b[A-Z]{3}\b|\d{1,2}:\d{2}|duration|left|ago|remaining")


def flight_code(flight: str) -> str | None:
    """'6E 935' / '6e-935' / 'IGO935' -> 'IGO935'."""
    s = re.sub(r"[\s\-]", "", flight or "").upper()
    m = re.fullmatch(r"([A-Z]{3})(\d{1,4}[A-Z]?)", s) or re.fullmatch(r"([A-Z0-9]{2})(\d{1,4}[A-Z]?)", s)
    if not m:
        return None
    airline, number = m.groups()
    return f"{ICAO.get(airline, airline)}{number}"


class FlightStatus(Tool):
    name = "flight_status"
    description = ("Live status of a flight by its flight number (e.g. '6E 935'): scheduled and actual/estimated "
                   "departure and arrival, delay, gate, terminal. Use this for any 'is my flight on time' / PNR "
                   "question once you know the flight number (it's on the ticket).")
    parameters = {"type": "object", "properties": {"flight": {"type": "string", "description": "e.g. 6E 935"}},
                  "required": ["flight"]}
    risk = "read"
    external = True
    timeout = 150

    def available(self, settings):
        return settings.browser_customers in ("owner", "all")

    def allowed_for(self, ctx):
        from app.tools.browser import BrowserOpen
        return BrowserOpen().allowed_for(ctx)

    async def run(self, ctx, flight: str):
        code = flight_code(flight)
        if not code:
            return f"Error: {flight!r} doesn't look like a flight number (expected something like 6E 935)."
        browser = getattr(ctx.services, "browser", None)
        if browser is None:
            return "Error: the browser isn't available, so live flight status can't be checked."
        url = f"https://www.flightaware.com/live/flight/{code}"
        try:
            await browser.open(ctx, url)
            page = await browser.read(ctx, max_chars=12_000)
        except BrowserError as e:
            return f"Error: couldn't load live status ({e})."
        text = page.split("--- Page text ---", 1)[-1].split("--- Interactive elements", 1)[0]
        lines, seen = [], set()
        for line in (x.strip() for x in text.splitlines()):
            if line and len(line) < 160 and _KEEP.search(line) and line not in seen:
                seen.add(line)
                lines.append(line)
            if len(lines) >= 45:
                break
        if not lines:
            return f"FlightAware had no live data for {code} right now ({url})."
        return f"Live status for {flight} ({code}) from FlightAware ({url}):\n" + "\n".join(lines)
