"""The human bits of a web task: the user solves CAPTCHAs / signs in on a live page, and sends OTPs on
WhatsApp that are typed in without the model ever seeing them."""
import time
import urllib.parse

import httpx
import pytest

from app.browser.live import make_link
from app.core.google_auth import _sig
from app.channels.base import IncomingMessage
from app.core.tasks_util import drain
from app.main import build_services, create_app
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, text
from tests.test_browser import _chromium_installed

needs_chromium = pytest.mark.skipif(not _chromium_installed(), reason="run: python -m playwright install chromium")

OTP_PAGE = """<html><head><title>Verify</title></head><body><p>Enter the code we sent you</p>
<form><input id=a maxlength=1><input maxlength=1><input maxlength=1><input maxlength=1><input maxlength=1>
<input maxlength=1><button type=submit>Verify</button></form>
<script>const boxes = [...document.querySelectorAll('input')];
boxes.forEach((b, i) => b.addEventListener('input', () => { if (b.value && boxes[i + 1]) boxes[i + 1].focus(); }));
</script></body></html>"""
CAPTCHA_PAGE = """<html><head><title>Are you human?</title></head><body style="margin:0">
<button id=human style="position:absolute;left:100px;top:100px;width:200px;height:80px"
 onclick="document.title='VERIFIED'">I'm not a robot</button></body></html>"""


def data_url(html):
    return "data:text/html," + urllib.parse.quote(html)


async def make(tmp_path, script=None):
    s = build_services(make_settings(tmp_path, public_base_url="https://agent.example.com"),
                       llm=FakeLLM(script or [text("ok")]))
    await s.start()
    return s


def client(s):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(s.settings, s)), base_url="http://t")


@needs_chromium
async def test_otp_is_typed_into_split_boxes_and_never_seen(tmp_path):
    s = await make(tmp_path, [text("Verified, carrying on.")])
    try:
        customer = s.registry.by_phone(OWNER)
        ctx = s.context(customer)
        await s.browser.open(ctx, data_url(OTP_PAGE))
        await s.browser.read(ctx)
        out = await s.tools.get("ask_for_code").run(ctx, element_id=1, site="naukri.com")
        assert "send the code naukri.com" in out

        assert await s.gateway.receive(IncomingMessage("local", OWNER, "m2", "123 456")) == "code"
        await drain()
        page = s.browser._sessions[ctx.customer_id].page
        assert await page.evaluate("() => [...document.querySelectorAll('input')].map(b => b.value).join('')") == "123456"

        await s.queue.run_until_idle()
        rows = [r["content"] for r in ctx.db.all("SELECT content FROM messages")]
        assert "123456" not in str(rows) and "123 456" not in str(rows)
        assert any("(hidden)" in r for r in rows)
        assert "123456" not in str(s.llm.calls) and "123 456" not in str(s.llm.calls)
        assert not s.registry.get(customer.id).settings.get("otp_wait")  # used once

        # Without a pending request a number is just a message.
        assert await s.gateway.receive(IncomingMessage("local", OWNER, "m3", "4321")) == "queued"
    finally:
        await s.stop()


@needs_chromium
async def test_user_solves_the_captcha_on_the_live_page(tmp_path):
    s = await make(tmp_path, [text("Thanks! On it.")])
    try:
        customer = s.registry.by_phone(OWNER)
        ctx = s.context(customer)
        await s.browser.open(ctx, data_url(CAPTCHA_PAGE))
        out = await s.tools.get("browser_show_user").run(ctx, reason="Solve the captcha")
        link = out.split("?link=")[1].split()[0]
        assert out.split(": ", 1)[1].startswith("https://agent.example.com/browser/live?link=")

        async with client(s) as c:
            page = await c.get(f"/browser/live?link={link}")
            assert page.status_code == 200 and "Solve the captcha" in page.text
            frame = await c.get(f"/browser/live/frame?link={link}")
            assert frame.status_code == 200 and frame.headers["content-type"] == "image/jpeg"
            assert (await c.post(f"/browser/live/act?link={link}", json={"kind": "click", "x": 200, "y": 140})).json()["ok"]
            assert await s.browser._sessions[ctx.customer_id].page.title() == "VERIFIED"

            assert (await c.post(f"/browser/live/done?link={link}")).json()["ok"]
            await s.queue.run_until_idle()
            last_user = ctx.db.one("SELECT content FROM messages WHERE role='user' ORDER BY id DESC LIMIT 1")
            assert last_user["content"].startswith("[Done")
            assert s.channels["local"].sent[-1]["text"] == "Thanks! On it."
            # Finished: the link stops working.
            assert (await c.get(f"/browser/live/frame?link={link}")).status_code == 410
    finally:
        await s.stop()


async def test_live_links_are_per_user_signed_and_expire(tmp_path):
    s = await make(tmp_path)
    try:
        customer = s.registry.by_phone(OWNER)
        link = make_link(s, customer.id, "x").split("?link=")[1]
        cid, nonce, exp, sig = link.split(".")
        async with client(s) as c:
            assert (await c.get(f"/browser/live?link={cid}.{nonce}.{exp}.{'0' * 32}")).status_code == 410
            old = make_link(s, customer.id, "y").split("?link=")[1]
            assert old != link
            assert (await c.get(f"/browser/live/frame?link={link}")).status_code == 410  # replaced by the new one
            past = int(time.time()) - 1  # a genuine, current nonce but an expired token
            s.registry.update_settings(customer.id, {"browser_link": {"nonce": nonce, "exp": past}})
            expired = f"{cid}.{nonce}.{past}.{_sig(s.settings.admin_token, 'live', cid, nonce, past)}"
            assert (await c.post(f"/browser/live/done?link={expired}")).status_code == 410
    finally:
        await s.stop()


async def test_prompt_lets_the_user_do_the_human_bits():
    from app.core.agent import SYSTEM_RULES
    assert "browser_show_user so THEY solve it" in SYSTEM_RULES
    assert "ask_for_code" in SYSTEM_RULES
    assert "Never solve or bypass it" in SYSTEM_RULES
