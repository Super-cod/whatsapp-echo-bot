"""Real Chromium against inline pages. Skipped if Playwright's Chromium isn't installed."""
import urllib.parse

import pytest

from app.browser.manager import click_is_risky
from app.channels.base import IncomingMessage
from app.main import build_services
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM, call, text


def _chromium_installed() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return __import__("os").path.exists(p.chromium.executable_path)
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _chromium_installed(), reason="run: python -m playwright install chromium")

SHOP = """<html><head><title>Shop</title></head><body>
<h1>Nice Headphones</h1><p>Price: 2,999</p>
<a href="#reviews">Reviews</a>
<form onsubmit="document.title='ORDERED'; return false;">
  <input name="q" placeholder="Search products" type="search">
  <input name="pw" type="password" value="hunter2">
  <button type="submit">Buy now</button>
</form></body></html>"""
SHOP_URL = "data:text/html," + urllib.parse.quote(SHOP)


async def make(tmp_path, script=None):
    s = build_services(make_settings(tmp_path), llm=FakeLLM(script or [text("ok")]))
    await s.start()
    return s


async def test_read_click_and_risk(tmp_path):
    s = await make(tmp_path)
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        await s.browser.open(ctx, SHOP_URL)
        page = await s.browser.read(ctx)
        assert "Nice Headphones" in page and "Price: 2,999" in page
        assert "'Reviews'" in page and "'Buy now'" in page
        body = page.split("Title:", 1)[1]  # (the data: URL itself contains the raw HTML)
        assert "hunter2" not in body  # password values are never shown to the model
        els = {e["label"]: e for e in s.browser._sessions[ctx.customer_id].elements.values()}
        assert click_is_risky(els["Buy now"]) is True
        assert click_is_risky(els["Reviews"]) is False

        click = s.tools.get("browser_click")
        assert await click.risk_for(ctx, {"element_id": els["Buy now"]["id"]}) == "high"
        assert await click.risk_for(ctx, {"element_id": els["Reviews"]["id"]}) == "read"
        assert await click.risk_for(ctx, {"element_id": 999}) == "high"  # unknown -> safe default
    finally:
        await s.stop()


async def test_buy_click_needs_approval_with_screenshot(tmp_path):
    s = await make(tmp_path)
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        await s.browser.open(ctx, SHOP_URL)
        await s.browser.read(ctx)
        buy = next(e["id"] for e in s.browser._sessions[ctx.customer_id].elements.values() if e["label"] == "Buy now")
        s.llm.script = [call("browser_read"), call("browser_click", element_id=buy), text("Ordered.")]

        await s.gateway.receive(IncomingMessage("local", OWNER, "m1", "buy the headphones"))
        await s.queue.run_until_idle(timeout=60)
        local = s.channels["local"]
        kinds = [e["type"] for e in local.sent]
        assert "image" in kinds and "buttons" in kinds  # screenshot attached to the approval
        assert await s.browser._call(ctx, lambda sess, c: sess.page.title()) == "Shop"  # not clicked yet

        await s.gateway.receive(IncomingMessage("local", OWNER, "m2", "yes"))
        await s.queue.run_until_idle(timeout=60)
        assert await s.browser._call(ctx, lambda sess, c: sess.page.title()) == "ORDERED"
        assert local.texts_to(OWNER)[-1] == "Ordered."
    finally:
        await s.stop()


async def test_profiles_are_per_customer(tmp_path):
    s = await make(tmp_path)
    try:
        a = s.context(s.registry.by_phone(OWNER))
        b = s.context(s.registry.create_customer(OTHER, "Bob"))
        await s.browser.open(a, SHOP_URL)
        assert any(a.browser_profile_dir.iterdir())  # Chromium wrote A's profile
        # B can't see A's open page...
        assert "No page open" in await s.tools.get("browser_read").run(b)
        # ...and B gets a browser of their own, while A's stays exactly where it was.
        await s.browser.open(b, "data:text/html,<title>B</title>")
        assert any(b.browser_profile_dir.iterdir())
        assert "Title: Shop" in await s.tools.get("browser_read").run(a)
        assert "Title: B" in await s.tools.get("browser_read").run(b)
    finally:
        await s.stop()


async def test_browser_open_refuses_local_network(tmp_path):
    s = await make(tmp_path)
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        out = await s.tools.get("browser_open").run(ctx, url="http://127.0.0.1:8000/chat")
        assert out.startswith("Error:")
    finally:
        await s.stop()
