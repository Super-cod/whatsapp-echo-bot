"""The agent's own Chromium, via Playwright. One separate browser per customer.

BROWSER_MODE=sandbox (default): each customer's Chromium runs inside their own sandbox
container (app/sandbox.py) and we drive it remotely. Nothing runs on this PC. Their cookies
and logins are saved to their own folder (browser_profile/state.json), so they survive restarts.

BROWSER_MODE=host: Chromium runs on this PC with a persistent profile per customer.

Sessions are per customer and independent: two customers can browse at the same time, and
an idle browser is closed after BROWSER_IDLE_TIMEOUT. Playwright runs on its own thread + event
loop, which keeps it working on Windows whatever loop uvicorn uses.
"""
import asyncio
import logging
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

# Clicking these needs the user's Yes. Whole words, so "booking" / "check booking" don't count as "book".
RISKY_RE = re.compile(r"\b(buy|pay|payment|purchase|order now|place order|checkout|check out|send|submit|confirm|delete|remove|"
                      r"post|publish|book|book now|subscribe|sign up|register|transfer|place order|donate|apply|"
                      r"upload|share|reply|tweet|save changes|proceed to pay|cancel booking|cancel ticket)\b", re.I)
# Buttons that only look something up are safe to press without asking.
LOOKUP_RE = re.compile(r"\b(search|find|look ?up|check|track|status|retrieve|view|show|get details|go|filter|"
                       r"sort|load more|more results|next page|previous|refresh)\b", re.I)

LIVE_KEYS = {"Enter", "Backspace", "Tab", "Escape", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Delete"}

COOKIE_WORDS = ("accept all", "accept cookies", "i agree", "agree", "allow all", "got it", "accept")

ELEMENTS_JS = r"""
() => {
  const sel = 'a[href], button, input:not([type=hidden]), textarea, select, [role=button], [role=link], ' +
              '[role=checkbox], [role=tab], [role=menuitem], [role=option], [contenteditable=true], summary';
  document.querySelectorAll('[data-agent-id]').forEach(e => e.removeAttribute('data-agent-id'));
  const out = []; let i = 0;
  for (const el of document.querySelectorAll(sel)) {
    const r = el.getBoundingClientRect(), st = getComputedStyle(el);
    if (r.width < 2 || r.height < 2 || st.visibility === 'hidden' || st.display === 'none') continue;
    i++; el.setAttribute('data-agent-id', String(i));
    const val = el.getAttribute('type') === 'password' ? '' : (el.value || '');
    const label = (el.innerText || val || el.getAttribute('aria-label') || el.getAttribute('placeholder') ||
                   el.getAttribute('title') || el.getAttribute('name') || '').trim().replace(/\s+/g, ' ').slice(0, 80);
    const form = el.closest('form');
    out.push({id: i, tag: el.tagName.toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase(),
              role: el.getAttribute('role') || '', label, href: (el.getAttribute('href') || '').slice(0, 120),
              in_form: !!form, form_has_password: !!(form && form.querySelector('input[type=password]')),
              password: el.getAttribute('type') === 'password'});
    if (i >= 150) break;
  }
  return out;
}
"""

# Ask the remote server for full Chromium (not the separate "headless shell" build).
_REMOTE_HEADERS = {"x-playwright-launch-options": '{"channel":"chromium"}'}


class BrowserError(RuntimeError):
    pass


@dataclass
class _Session:
    customer_id: str
    profile_dir: Path
    browser: object = None      # remote Browser (sandbox mode)
    context: object = None
    page: object = None
    elements: dict = field(default_factory=dict)
    last_used: float = 0.0
    blocked: int = 0            # ad/tracker requests dropped since the last browser_read
    hold_until: float = 0.0     # kept open past the idle timeout while the user is doing a step themselves
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class BrowserManager:
    def __init__(self, settings, sandbox=None):
        self.s = settings
        self.sandbox = sandbox
        self._loop: asyncio.AbstractEventLoop | None = None
        self._pw = None
        self._sessions: dict[str, _Session] = {}
        self._idle_task = None
        self._filter = None
        if settings.browser_adblock:
            from app.browser.blocker import AdFilter
            self._filter = AdFilter(settings.browser_blocklist or None, settings.browser_adblock_allow)

    @property
    def mode(self) -> str:
        return "host" if self.s.browser_mode == "host" else "sandbox"

    # --- threading plumbing ---------------------------------------------------------------
    def _ensure_loop(self):
        if self._loop:
            return
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        ready = threading.Event()

        def run():
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        threading.Thread(target=run, name="browser", daemon=True).start()
        ready.wait()
        self._loop = loop

    async def _call(self, ctx, coro_fn, *args, timeout: float = 120):
        """Run coro_fn(session, *args) on the browser thread, one action at a time per customer."""
        self._ensure_loop()

        async def guarded():
            sess = self._sessions.get(ctx.customer_id)
            if sess is None:
                sess = self._sessions[ctx.customer_id] = _Session(ctx.customer_id, Path(ctx.browser_profile_dir))
            async with sess.lock:
                sess.last_used = time.monotonic()
                try:
                    return await coro_fn(sess, ctx, *args)
                except Exception as e:
                    if not _is_closed_error(e):
                        raise
                    # The browser went away (crash, sandbox restarted…): start fresh instead of
                    # reusing a dead connection.
                    log.warning("Browser for %s was closed (%s); reconnecting", ctx.customer_id, type(e).__name__)
                    await self._close_session(sess)
                    if getattr(coro_fn, "retry_on_restart", False):
                        return await coro_fn(sess, ctx, *args)
                    raise BrowserError("The browser had to restart, so the open page was lost. "
                                       "Open it again with browser_open.")
        fut = asyncio.run_coroutine_threadsafe(guarded(), self._loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        except asyncio.TimeoutError:
            fut.cancel()
            raise BrowserError(f"Browser action timed out after {timeout}s")

    # --- lifecycle (browser thread) ---------------------------------------------------------------
    async def _playwright(self):
        if self._pw is None:
            from playwright.async_api import async_playwright
            self._pw = await async_playwright().start()
        if self._idle_task is None:
            self._idle_task = asyncio.get_running_loop().create_task(self._idle_closer())
        return self._pw

    async def _page_for(self, sess: _Session, ctx):
        if sess.browser is not None and not sess.browser.is_connected():
            log.info("Browser connection for %s was lost; reconnecting", sess.customer_id)
            await self._close_session(sess)
        if sess.context is None:
            pw = await self._playwright()
            sess.profile_dir.mkdir(parents=True, exist_ok=True)
            if self.mode == "sandbox":
                if self.sandbox is None:
                    raise BrowserError("The browser isn't available right now.")
                try:
                    endpoint = await self.sandbox.browser_endpoint(ctx.customer_id, ctx.files_dir)
                except Exception as e:
                    raise BrowserError(f"The browser couldn't start: {e}")
                sess.browser = await self._connect(pw, endpoint)
                state = sess.profile_dir / "state.json"
                sess.context = await sess.browser.new_context(
                    storage_state=str(state) if state.exists() else None,
                    viewport={"width": 1280, "height": 900}, accept_downloads=False,
                    locale="en-IN", timezone_id=self.s.timezone)
            else:
                # BROWSER_EXECUTABLE (e.g. Brave) replaces Playwright's Chromium; otherwise channel="chromium"
                # runs full Chromium even when headless (not the stripped headless shell).
                browser_kw = ({"executable_path": self.s.browser_executable} if self.s.browser_executable
                              else {"channel": "chromium"})
                sess.context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(sess.profile_dir), headless=self.s.browser_headless,
                    viewport={"width": 1280, "height": 900}, accept_downloads=False,
                    locale="en-IN", timezone_id=self.s.timezone,
                    args=["--disable-blink-features=AutomationControlled"], **browser_kw)
            sess.context.set_default_timeout(15_000)
            if self._filter or self.s.browser_block_media:
                await sess.context.route("**/*", self._router_for(sess))
            sess.context.on("page", lambda page, s=sess: self._on_new_page(s, page))
            sess.page = sess.context.pages[0] if sess.context.pages else await sess.context.new_page()
            sess.page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
            sess.elements = {}
        if sess.page is None or sess.page.is_closed():
            sess.page = await sess.context.new_page()
        return sess.page

    def _router_for(self, sess: _Session):
        # (A one-argument handler on purpose: Playwright passes (route, request) to handlers that take two.)
        async def handler(route):
            await self._route(route, sess)
        return handler

    async def _route(self, route, sess: _Session):
        """Drop ad/tracker requests (and video/audio) before they load. The page the user opened
        always loads; only things embedded in it are filtered. Fails open: on any error the
        request simply continues, so filtering can never hang a page."""
        try:
            req = route.request
            try:
                frame = req.frame
                main_navigation = req.is_navigation_request() and frame.parent_frame is None
                page_url = frame.url if frame else ""
            except Exception:
                main_navigation, page_url = False, ""
            if not main_navigation:
                if self._filter and self._filter.is_blocked(req.url, page_url):
                    sess.blocked += 1
                    return await route.abort("blockedbyclient")
                if self.s.browser_block_media and req.resource_type == "media":
                    return await route.abort("blockedbyclient")
        except Exception as e:
            log.debug("ad filter error (letting the request through): %s", e)
        try:
            await route.continue_()
        except Exception:
            pass  # the page navigated away or closed meanwhile

    @staticmethod
    async def _connect(pw, endpoint: str):
        last = None
        for _ in range(20):  # the server inside a fresh container needs a moment
            try:
                return await pw.chromium.connect(endpoint, headers=_REMOTE_HEADERS, timeout=10_000)
            except Exception as e:
                last = e
                await asyncio.sleep(1)
        raise BrowserError(f"The browser couldn't start: {last}")

    @staticmethod
    def _on_new_page(sess: _Session, page):
        sess.page = page  # follow popups / target=_blank links
        page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))

    async def _save_state(self, sess: _Session):
        """Keep this customer's cookies/logins in their own folder (sandbox mode)."""
        if self.mode == "sandbox" and sess.context is not None:
            try:
                await sess.context.storage_state(path=str(sess.profile_dir / "state.json"))
            except Exception as e:
                log.debug("Could not save browser state: %s", e)

    async def _close_session(self, sess: _Session):
        await self._save_state(sess)
        for obj in (sess.context, sess.browser):
            if obj is not None:
                try:
                    await obj.close()
                except Exception:
                    pass
        sess.browser = sess.context = sess.page = None
        sess.elements = {}

    async def _idle_closer(self):
        while True:
            await asyncio.sleep(15)
            for sess in list(self._sessions.values()):
                if sess.context and time.monotonic() - sess.last_used > self.s.browser_idle_timeout                         and time.time() > sess.hold_until:
                    async with sess.lock:
                        log.info("Closing idle browser for %s", sess.customer_id)
                        await self._close_session(sess)

    async def shutdown(self):
        if not self._loop:
            return

        async def stop():
            if self._idle_task:
                self._idle_task.cancel()
                self._idle_task = None
            for sess in list(self._sessions.values()):
                await self._close_session(sess)
            if self._pw:
                await self._pw.stop()
                self._pw = None
        fut = asyncio.run_coroutine_threadsafe(stop(), self._loop)
        try:
            await asyncio.wait_for(asyncio.wrap_future(fut), 30)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop = None

    # --- operations (called from the app loop) ---------------------------------------------------
    async def open(self, ctx, url: str) -> str:
        async def op(sess, ctx):
            page = await self._page_for(sess, ctx)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            except Exception as e:
                raise BrowserError(f"Could not open {url}: {e}")
            await self._settle(page)
            await self._dismiss_cookies(page)
            await self._save_state(sess)
            return f"Opened {page.url} — title: {await page.title()}"
        op.retry_on_restart = True  # opening a page is safe to simply try again on a fresh browser
        return await self._call(ctx, op)

    async def read(self, ctx, max_chars: int = 8000) -> str:
        async def op(sess, ctx):
            page = self._require_page(sess)
            await self._settle(page)
            elements = await page.evaluate(ELEMENTS_JS)
            sess.elements = {e["id"]: e for e in elements}
            text = (await page.evaluate("() => document.body ? document.body.innerText : ''")).strip()
            if len(text) > max_chars:
                text = text[:max_chars] + "\n…[page text truncated]"
            lines = [f"[{e['id']}] {e['tag']}{'/' + e['type'] if e['type'] else ''} "
                     f"{'(password) ' if e['password'] else ''}{e['label']!r}"
                     f"{' -> ' + e['href'] if e['href'] else ''}" for e in elements]
            blocked = f" ({sess.blocked} ad/tracker requests blocked)" if sess.blocked else ""
            sess.blocked = 0
            return (f"URL: {page.url}\nTitle: {await page.title()}{blocked}\n\n--- Page text ---\n{text}\n\n"
                    f"--- Interactive elements (use the number with browser_click / browser_type) ---\n"
                    + "\n".join(lines))
        return await self._call(ctx, op)

    def element(self, ctx, element_id: int) -> dict | None:
        sess = self._sessions.get(ctx.customer_id)
        try:
            return sess.elements.get(int(element_id)) if sess else None
        except (TypeError, ValueError):
            return None

    async def click(self, ctx, element_id: int) -> str:
        async def op(sess, ctx):
            page = self._require_page(sess)
            loc = page.locator(f'[data-agent-id="{int(element_id)}"]')
            if await loc.count() == 0:
                raise BrowserError(f"Element {element_id} not found; call browser_read again.")
            await loc.first.click(timeout=10_000)
            await self._settle(page)
            await self._save_state(sess)
            return f"Clicked [{element_id}]. Now at {sess.page.url} — {await sess.page.title()}"
        return await self._call(ctx, op)

    async def type(self, ctx, element_id: int, text: str, submit: bool = False) -> str:
        async def op(sess, ctx):
            page = self._require_page(sess)
            loc = page.locator(f'[data-agent-id="{int(element_id)}"]')
            if await loc.count() == 0:
                raise BrowserError(f"Element {element_id} not found; call browser_read again.")
            await loc.first.fill(text, timeout=10_000)
            if submit:
                await loc.first.press("Enter")
                await self._settle(page)
                await self._save_state(sess)
            return f"Typed into [{element_id}]{' and pressed Enter' if submit else ''}. Now at {sess.page.url}"
        return await self._call(ctx, op)

    async def press(self, ctx, key: str) -> str:
        async def op(sess, ctx):
            page = self._require_page(sess)
            await page.keyboard.press(key)
            await self._settle(page)
            return f"Pressed {key}. Now at {sess.page.url}"
        return await self._call(ctx, op)

    async def focused_in_form(self, ctx) -> bool:
        async def op(sess, ctx):
            page = self._require_page(sess)
            return await page.evaluate("() => { const a = document.activeElement; return !!(a && (a.closest('form') || "
                                       "['input','textarea'].includes(a.tagName.toLowerCase()))); }")
        try:
            return await self._call(ctx, op)
        except Exception:
            return True  # unknown -> treat as risky

    async def screenshot(self, ctx, path: Path, highlight: int | None = None) -> Path:
        async def op(sess, ctx):
            page = self._require_page(sess)
            if highlight is not None:
                await page.evaluate(
                    "(id) => { const e = document.querySelector(`[data-agent-id=\"${id}\"]`);"
                    " if (e) { e.scrollIntoView({block: 'center'}); e.style.outline = '4px solid red'; } }",
                    int(highlight))
            path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(path))  # written on this side, into the customer's own folder
            return path
        return await self._call(ctx, op)

    async def back(self, ctx) -> str:
        async def op(sess, ctx):
            page = self._require_page(sess)
            await page.go_back()
            await self._settle(page)
            return f"Went back to {page.url}"
        return await self._call(ctx, op)

    async def fill_secret(self, ctx, element_id: int, secret: str):
        """Type a stored secret (password) without it ever passing through the model."""
        async def op(sess, ctx):
            page = self._require_page(sess)
            await page.locator(f'[data-agent-id="{int(element_id)}"]').first.fill(secret, timeout=10_000)
        await self._call(ctx, op)

    async def type_secret(self, ctx, element_id: int, secret: str):
        """Type a code the user sent (OTP) without it passing through the model. Typed key by key, so
        split boxes (one digit each) that move to the next box by themselves work too."""
        async def op(sess, ctx):
            page = self._require_page(sess)
            loc = page.locator(f'[data-agent-id="{int(element_id)}"]')
            if await loc.count() == 0:
                raise BrowserError("The code box isn't on the page any more.")
            await loc.first.fill("", timeout=10_000)
            await loc.first.click(timeout=10_000)
            await page.keyboard.type(secret, delay=60)
            await self._save_state(sess)
        await self._call(ctx, op)

    def hold(self, ctx, seconds: float):
        """Keep this user's browser (and the page they need) open while they do a step themselves."""
        sess = self._sessions.get(ctx.customer_id)
        if sess:
            sess.hold_until = time.time() + seconds

    # --- live view: the user sees the page and taps / types on it (captchas, their own logins) ------
    async def frame(self, ctx) -> tuple[bytes, str]:
        async def op(sess, ctx):
            page = self._require_page(sess)
            return await page.screenshot(type="jpeg", quality=60), page.url
        return await self._call(ctx, op, timeout=20)

    async def live_input(self, ctx, kind: str, x: float = 0, y: float = 0, text: str = "", key: str = "",
                         dy: float = 0) -> str:
        async def op(sess, ctx):
            page = self._require_page(sess)
            if kind == "click":
                await page.mouse.click(x, y)
            elif kind == "type":
                await page.keyboard.type(text[:500], delay=30)
            elif kind == "key" and key in LIVE_KEYS:
                await page.keyboard.press(key)
            elif kind == "scroll":
                await page.mouse.wheel(0, max(-3000, min(3000, dy)))
            elif kind == "back":
                await page.go_back()
            else:
                raise BrowserError(f"Unknown action {kind!r}")
            try:
                await sess.page.wait_for_load_state("domcontentloaded", timeout=3_000)
            except Exception:
                pass
            await self._save_state(sess)
            return sess.page.url
        return await self._call(ctx, op, timeout=30)

    async def current_url(self, ctx) -> str | None:
        async def op(sess, ctx):
            return sess.page.url if sess.page and not sess.page.is_closed() else None
        return await self._call(ctx, op)

    async def close(self, ctx) -> str:
        async def op(sess, ctx):
            await self._close_session(sess)
            return "Browser closed."
        return await self._call(ctx, op)

    # --- helpers (browser thread) ------------------------------------------------------------------
    @staticmethod
    def _require_page(sess: _Session):
        if sess.page is None or sess.page.is_closed():
            raise BrowserError("No page open. Use browser_open first.")
        return sess.page

    @staticmethod
    async def _settle(page):
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10_000)
            await page.wait_for_load_state("networkidle", timeout=3_000)
        except Exception:
            pass

    @staticmethod
    async def _dismiss_cookies(page):
        for word in COOKIE_WORDS:
            try:
                btn = page.get_by_role("button", name=word, exact=False)
                if await btn.count() and await btn.first.is_visible():
                    await btn.first.click(timeout=2_000)
                    return
            except Exception:
                continue


def _is_closed_error(e: Exception) -> bool:
    msg = f"{type(e).__name__} {e}".lower()
    return any(s in msg for s in ("targetclosed", "has been closed", "browser closed", "connection closed",
                                  "websocket closed", "browser has disconnected"))


def click_is_risky(el: dict | None) -> bool:
    """Clicking something that submits, buys, sends, deletes or posts needs approval.
    Pure lookups (search, check status, retrieve booking, track) don't."""
    if el is None:
        return True  # unknown element: be safe
    label = el.get("label") or ""
    if RISKY_RE.search(label):
        return True
    if el.get("form_has_password"):
        return True  # signing in to an account: ask first
    if LOOKUP_RE.search(label):
        return False
    if el["tag"] == "input" and el["type"] in ("submit", "image"):
        return True
    if el["tag"] == "button" and el.get("in_form") and el["type"] in ("", "submit"):
        return True
    return False
