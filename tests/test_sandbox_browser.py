"""Each customer gets their own browser in their own sandbox (a local Playwright server stands in for
the container). Separate cookies, logins kept per customer, forms that only look things up run freely."""
import socket
import subprocess
import sys
import time
import urllib.parse

import pytest

from app.browser.manager import click_is_risky
from app.channels.base import IncomingMessage
from app.main import build_services
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM, call, text
from tests.test_browser import _chromium_installed

pytestmark = pytest.mark.skipif(not _chromium_installed(), reason="run: python -m playwright install chromium")

SECRET = "test-secret-path"
PNR_PAGE = "data:text/html," + urllib.parse.quote("""<title>Manage booking</title>
<form onsubmit="document.body.innerHTML='<h1>PNR A7I8TF: Confirmed, 6E 2341, BLR-DEL 07:10, Seat 14C</h1>'; return false;">
  <input id=pnr placeholder="PNR / Booking reference">
  <input id=ln placeholder="Last name">
  <button type=submit>Retrieve booking</button>
</form>""")


@pytest.fixture(scope="module")
def browser_server():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-m", "playwright", "run-server", "--port", str(port),
                             "--host", "127.0.0.1", "--path", f"/{SECRET}"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(4)
    yield f"ws://127.0.0.1:{port}/{SECRET}"
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


class FakeSandbox:
    def __init__(self, endpoint):
        self.endpoint, self.started = endpoint, []

    async def browser_endpoint(self, customer_id, workspace):
        self.started.append(customer_id)
        return self.endpoint

    async def check(self):
        return None

    async def stop_all(self):
        pass


async def make(tmp_path, endpoint, llm=None):
    s = build_services(make_settings(tmp_path, browser_mode="sandbox"), llm=llm or FakeLLM())
    s.browser.sandbox = FakeSandbox(endpoint)
    await s.start()
    return s


async def test_each_customer_has_their_own_sandboxed_browser(tmp_path, browser_server):
    s = await make(tmp_path, browser_server)
    try:
        a = s.context(s.registry.by_phone(OWNER))
        b = s.context(s.registry.create_customer(OTHER, "Bob"))
        await s.browser.open(a, "data:text/html,<title>A page</title>")
        await s.browser.open(b, "data:text/html,<title>B page</title>")
        assert "Title: A page" in await s.browser.read(a)  # both open at once, independent
        assert "Title: B page" in await s.browser.read(b)
        assert s.browser.sandbox.started == [a.customer_id, b.customer_id]  # each in their own sandbox

        # A logs in somewhere; B must not see it, and A keeps it after a restart.
        sess_a = s.browser._sessions[a.customer_id]
        await s.browser._call(a, lambda sess, c: sess.context.add_cookies(
            [{"name": "session", "value": "A-login", "url": "https://example.com"}]))
        cookies_b = await s.browser._call(b, lambda sess, c: sess.context.cookies("https://example.com"))
        assert cookies_b == []
        await s.browser.close(a)
        assert (a.browser_profile_dir / "state.json").exists() and not (b.browser_profile_dir / "state.json").read_text().count("A-login")
        await s.browser.open(a, "data:text/html,<title>again</title>")
        cookies_a = await s.browser._call(a, lambda sess, c: sess.context.cookies("https://example.com"))
        assert [c["value"] for c in cookies_a] == ["A-login"]
        assert sess_a is s.browser._sessions[a.customer_id]
    finally:
        await s.stop()


async def test_agent_checks_a_pnr_without_asking(tmp_path, browser_server):
    """A lookup form (PNR + last name -> Retrieve booking) runs without an approval prompt."""
    def script(messages, tools):
        results = [m for m in messages if m["role"] == "tool"]
        n = len(results)
        if n == 0:
            return call("browser_open", url="https://airline.example/manage")
        if n == 1:
            return call("browser_read")
        if n == 2:
            return call("browser_type", element_id=1, text="A7I8TF")
        if n == 3:
            return call("browser_type", element_id=2, text="Sharma")
        if n == 4:
            return call("browser_click", element_id=3)
        if n == 5:
            return call("browser_read")
        return text("Your PNR A7I8TF is confirmed: 6E 2341, BLR→DEL 07:10, seat 14C ✈️")

    s = await make(tmp_path, browser_server, llm=FakeLLM(script))
    # Let the 'airline site' resolve to our test page.
    import app.tools.browser as bt
    orig_open = s.browser.open

    async def open_test_page(ctx, url):
        return await orig_open(ctx, PNR_PAGE)
    s.browser.open = open_test_page
    real_check = bt.assert_public_url

    async def allow(url):
        return None
    bt.assert_public_url = allow
    try:
        await s.gateway.receive(IncomingMessage("local", OWNER, "m1", "check my PNR A7I8TF, last name Sharma"))
        await s.queue.run_until_idle(timeout=90)
        local = s.channels["local"]
        assert not [e for e in local.sent if e["type"] == "buttons"]  # no approval needed for a lookup
        page = [m for m in s.llm.calls[-1]["messages"] if m["role"] == "tool"][-1]["content"]
        assert "PNR A7I8TF: Confirmed" in page
        assert local.texts_to(OWNER)[-1].startswith("Your PNR A7I8TF is confirmed")
    finally:
        bt.assert_public_url = real_check
        await s.stop()


async def test_browser_recovers_after_it_was_closed(tmp_path, browser_server):
    """Your PNR bug: the sandbox browser went away and the next open failed with TargetClosedError."""
    s = await make(tmp_path, browser_server)
    try:
        a = s.context(s.registry.by_phone(OWNER))
        await s.browser.open(a, "data:text/html,<title>first</title>")
        # Kill the remote browser connection behind the session's back (crash / sandbox restart).
        await s.browser._call(a, lambda sess, c: sess.browser.close())
        out = await s.browser.open(a, "data:text/html,<title>after crash</title>")
        assert "after crash" in out
        assert "Title: after crash" in await s.browser.read(a)
    finally:
        await s.stop()


def test_lookup_buttons_are_safe_but_actions_ask_first():
    btn = lambda label, **kw: {"tag": "button", "type": "submit", "label": label, "in_form": True, **kw}
    assert click_is_risky(btn("Retrieve booking")) is False
    assert click_is_risky(btn("Check status")) is False
    assert click_is_risky(btn("Search flights")) is False
    assert click_is_risky(btn("Track order")) is False
    assert click_is_risky(btn("Book now")) is True
    assert click_is_risky(btn("Cancel booking")) is True
    assert click_is_risky(btn("Proceed to pay")) is True
    assert click_is_risky(btn("Send message")) is True
    assert click_is_risky(btn("Continue")) is True  # unknown form submit: ask
    assert click_is_risky(btn("Search", form_has_password=True)) is True  # sign-in forms always ask


def test_flight_codes():
    from app.tools.flights import flight_code
    assert flight_code("6E 935") == "IGO935" and flight_code("6e-935") == "IGO935"
    assert flight_code("AI 101") == "AIC101" and flight_code("QP1326") == "AKJ1326"
    assert flight_code("IGO935") == "IGO935" and flight_code("EK 512") == "UAE512"
    assert flight_code("hello") is None and flight_code("") is None


async def test_flight_status_reads_live_page_in_the_users_browser(tmp_path, browser_server):
    page = "data:text/html," + urllib.parse.quote(
        "<title>6E935</title><div>6E935 IndiGo</div><div>BLR Bengaluru</div><div>DEL Delhi</div>"
        "<div>departing from GATE 3</div><div>12:15 IST (on time)</div><div>arriving at TERMINAL 3</div>"
        "<div>13:55 IST (on time)</div><footer>Cookie settings Privacy</footer>")
    s = await make(tmp_path, browser_server)
    orig = s.browser.open

    async def open_test(ctx, url):
        assert url == "https://www.flightaware.com/live/flight/IGO935"
        return await orig(ctx, page)
    s.browser.open = open_test
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        out = await s.tools.get("flight_status").run(ctx, flight="6E 935")
        assert "GATE 3" in out and "12:15 IST (on time)" in out and "13:55 IST (on time)" in out
        assert "Cookie settings" not in out
    finally:
        await s.stop()
