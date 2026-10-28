"""Web search with a pluggable provider (SEARCH_PROVIDER in .env)."""
import html
import re
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from app.tools._web import USER_AGENT
from app.tools.base import Tool


async def _tavily(client, key, q, n):
    # "advanced" depth returns the most relevant passages of each page, so research works
    # even for sites that don't allow direct reading.
    r = await client.post("https://api.tavily.com/search", headers={"Authorization": f"Bearer {key}"},
                          json={"query": q, "max_results": n, "search_depth": "advanced"})
    r.raise_for_status()
    return [(x["title"], x["url"], x.get("content", "")[:1500]) for x in r.json().get("results", [])]


async def _brave(client, key, q, n):
    r = await client.get("https://api.search.brave.com/res/v1/web/search", params={"q": q, "count": n},
                         headers={"X-Subscription-Token": key, "Accept": "application/json"})
    r.raise_for_status()
    return [(x["title"], x["url"], x.get("description", "")) for x in r.json().get("web", {}).get("results", [])]


async def _serpapi(client, key, q, n):
    r = await client.get("https://serpapi.com/search.json", params={"q": q, "api_key": key, "engine": "google", "num": n})
    r.raise_for_status()
    return [(x["title"], x["link"], x.get("snippet", "")) for x in r.json().get("organic_results", [])]


_DDG_RESULT = re.compile(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>.*?class="result__snippet"[^>]*>(.*?)</a>', re.S)


def _clean(s):
    return html.unescape(re.sub(r"<[^>]+>", "", s)).strip()


async def _duckduckgo(client, key, q, n):
    r = await client.post("https://html.duckduckgo.com/html/", data={"q": q}, headers={"User-Agent": USER_AGENT})
    r.raise_for_status()
    out = []
    for href, title, snippet in _DDG_RESULT.findall(r.text):
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        if href.startswith("//"):
            href = "https:" + href
        if "duckduckgo.com/y.js" in href:  # ads
            continue
        out.append((_clean(title), href, _clean(snippet)))
        if len(out) >= n:
            break
    return out


PROVIDERS = {"tavily": _tavily, "brave": _brave, "serpapi": _serpapi, "duckduckgo": _duckduckgo}


class WebSearch(Tool):
    name = "web_search"
    description = "Search the web. Returns titles, URLs and snippets. Use web_fetch to read a result."
    parameters = {"type": "object", "properties": {
        "query": {"type": "string"},
        "max_results": {"type": "integer", "default": 5}}, "required": ["query"]}
    risk = "read"
    external = True
    timeout = 30

    async def run(self, ctx, query, max_results=5):
        s = ctx.services.settings
        n = max(1, min(int(max_results), 10))
        # The keyed search API (if set) first, then DuckDuckGo's free HTML page.
        order = [s.search_provider] if s.search_provider in ("tavily", "brave", "serpapi") and s.search_api_key else []
        order += ["duckduckgo"]
        results, problems = [], []
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
            for provider in order:
                try:
                    results = await PROVIDERS[provider](client, s.search_api_key, query, n)
                except Exception as e:
                    problems.append(f"{provider}: {type(e).__name__}")
                    continue
                if results:
                    break
                problems.append(f"{provider}: no results/blocked")
        if not results:
            hint = "" if order[0] != "duckduckgo" else (
                " The free search is being rate-limited; a search API key (SEARCH_PROVIDER=tavily) fixes this.")
            return f"No results for {query!r} ({'; '.join(problems)}).{hint}"
        return "\n\n".join(f"{i}. {t}\n{u}\n{sn}" for i, (t, u, sn) in enumerate(results, 1))
