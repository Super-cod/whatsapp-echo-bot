import re
from urllib.parse import urljoin

import httpx

from app.tools._web import USER_AGENT, BlockedURL, assert_public_url, html_to_text
from app.tools.base import Tool

MAX_BYTES = 3_000_000
MAX_REDIRECTS = 5
MAX_TEXT = 20_000
HEADERS = {"User-Agent": USER_AGENT,
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
           "Accept-Language": "en-IN,en;q=0.9"}
# Pages that are really a "you're blocked / prove you're human" wall, not content.
BOT_WALL = re.compile(r"just a moment|cf-chl|captcha|are you a robot|unusual traffic|access denied|"
                      r"you have been blocked|attention required|enable javascript and cookies", re.IGNORECASE)


async def fetch_public(url: str) -> tuple[str, int, str, bytes, str]:
    """GET a public URL. Every redirect hop is checked before it is requested.
    Returns (final_url, status, content_type, body, encoding)."""
    async with httpx.AsyncClient(timeout=25, follow_redirects=False, headers=HEADERS) as client:
        for _ in range(MAX_REDIRECTS + 1):
            await assert_public_url(url)
            async with client.stream("GET", url) as r:
                if r.is_redirect and "location" in r.headers:
                    url = urljoin(url, r.headers["location"])
                    continue
                chunks, size = [], 0
                async for chunk in r.aiter_bytes():
                    chunks.append(chunk)
                    size += len(chunk)
                    if size > MAX_BYTES:
                        break
                return url, r.status_code, r.headers.get("content-type", ""), b"".join(chunks), r.encoding or "utf-8"
    raise BlockedURL("Too many redirects")


class WebFetch(Tool):
    name = "web_fetch"
    description = ("Fetch a public web page and return its readable text. Some sites refuse automated "
                   "readers; if one does, use a different source instead of retrying.")
    parameters = {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}
    risk = "read"
    external = True
    timeout = 40

    async def run(self, ctx, url):
        try:
            final, status, ctype, body, encoding = await fetch_public(url)
        except BlockedURL as e:
            return f"Error: {e}"
        except httpx.HTTPError as e:
            return f"Error: could not fetch {url}: {type(e).__name__}: {e}"
        raw = body.decode(encoding, errors="replace")
        if "html" in ctype or raw.lstrip()[:15].lower().startswith(("<!doctype", "<html")):
            title, text = html_to_text(raw)
            if status in (401, 403, 429) or (len(text) < 2000 and BOT_WALL.search(title + " " + text[:2000])):
                return f"Error: {final} doesn't allow automated reading (HTTP {status}). Use another source."
            if status >= 400:
                return f"Error: HTTP {status} from {final}"
            return f"Title: {title}\nURL: {final}\n\n{text[:MAX_TEXT]}"
        if status >= 400:
            return f"Error: HTTP {status} from {final}"
        if ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
            return raw[:MAX_TEXT]
        return f"Error: unsupported content type {ctype or 'unknown'} at {final}"
