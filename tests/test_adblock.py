"""Ad/tracker filtering in the agent's browser."""
import urllib.parse

from app.browser.blocker import AdFilter
from app.main import build_services
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM
from tests.test_browser import _chromium_installed
import pytest


def test_filter_rules(tmp_path):
    f = AdFilter(allow_sites=["broken-with-adblock.in"])
    page = "https://indianexpress.com/section/technology/"
    assert f.is_blocked("https://securepubads.g.doubleclick.net/tag/js/gpt.js", page)   # subdomain of a listed one
    assert f.is_blocked("https://cdn.taboola.com/libtrc/loader.js", page)
    assert not f.is_blocked("https://indianexpress.com/wp-content/app.js", page)          # the site itself
    assert not f.is_blocked("https://images.indianexpress.com/a.jpg", page)
    assert not f.is_blocked("https://notdoubleclick.net/x.js", page)                      # only real (sub)domains
    assert not f.is_blocked("data:text/html,hi", page)
    # The page you deliberately open is never filtered, even on an ad network's own site.
    assert not f.is_blocked("https://www.taboola.com/logo.png", "https://www.taboola.com/")
    # Per-site allowlist for sites that break with blocking.
    assert not f.is_blocked("https://ads.doubleclick.net/x", "https://www.broken-with-adblock.in/apply")

    hosts = tmp_path / "hosts.txt"
    hosts.write_text("# comment\n0.0.0.0 tracker.example.org\n127.0.0.1 localhost\nads.example.net\n")
    g = AdFilter(hosts, builtin=False)
    assert g.blocked == {"tracker.example.org", "ads.example.net"}
    assert g.is_blocked("https://cdn.tracker.example.org/p.gif", page)


@pytest.mark.skipif(not _chromium_installed(), reason="run: python -m playwright install chromium")
async def test_browser_blocks_ads_but_loads_the_page(tmp_path):
    # A page that loads one ad script and one first-party-like script; each reports back in the title.
    html = """<title>start</title><script>
      const done = [];
      function mark(n){ done.push(n); document.title = done.sort().join(','); }
    </script>
    <script src="https://securepubads.g.doubleclick.net/tag/js/gpt.js" onerror="mark('ad-blocked')" onload="mark('ad-loaded')"></script>
    <h1>Real article text</h1>"""
    s = build_services(make_settings(tmp_path, browser_mode="host"), llm=FakeLLM())
    await s.start()
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        await s.browser.open(ctx, "data:text/html," + urllib.parse.quote(html))
        out = await s.browser.read(ctx)
        title = out.split("Title: ", 1)[1].split("\n", 1)[0]  # (the data: URL itself contains the raw HTML)
        assert title == "ad-blocked (1 ad/tracker requests blocked)"
        assert "Real article text" in out
    finally:
        await s.stop()


async def test_adblock_can_be_turned_off(tmp_path):
    s = build_services(make_settings(tmp_path, browser_adblock=False), llm=FakeLLM())
    assert s.browser._filter is None
