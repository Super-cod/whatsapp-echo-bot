"""The agent's own Chromium, via Playwright.

- One persistent profile per customer (data/customers/<id>/browser_profile), so logins survive restarts.
- One browser open at a time; switching customer closes the previous one. Closed after idle timeout.
- Playwright runs on its own thread + event loop. That keeps it working on Windows even when
  uvicorn's --reload switches the main loop to one that can't start subprocesses.
"""
import asyncio
import logging
import sys
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

RISKY_WORDS = ("buy", "pay", "purchase", "order", "checkout", "check out", "send", "submit", "confirm",
               "delete", "remove", "post", "publish", "book", "subscribe", "sign up", "register",
               "transfer", "place", "donate", "apply", "upload", "share", "reply", "tweet", "save changes")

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
    out.push({id: i, tag: el.tagName.toLowerCase(), type: (el.getAttribute('type') || '').toLowerCase(),
              role: el.getAttribute('role') || '', label, href: (el.getAttribute('href') || '').slice(0, 120),
              in_form: !!el.closest('form'), password: el.getAttribute('type') === 'password'});
    if (i >= 150) break;
  }
  return out;
}
"""


class BrowserError(RuntimeError):
    pass


class BrowserManager:
    def __init__(self, settings):
        self.s = settings
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._pw = None
        self._context = None
        self._page = None
        self._customer: str | None = None
        self._elements: dict[int, dict] = {}
        self._last_used = 0.0
        self._lock: asyncio.Lock | None = None
        self._idle_task = None

    # --- threading plumbing ---------------------------------------------------------------
    def _ensure_loop(self):
        if self._loop:
            return
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        ready = threading.Event()

        def run():
            asyncio.set_event_loop(loop)
            self._lock = asyncio.Lock()
            ready.set()
            loop.run_forever()

        self._thread = threading.Thread(target=run, name="browser", daemon=True)
        self._thread.start()
        ready.wait()
        self._loop = loop

    async def _call(self, coro_fn, *args, timeout: float = 90):
        """Run coro_fn(*args) on the browser thread and await the result here."""
        self._ensure_loop()

        async def guarded():
            async with self._lock:
                return await coro_fn(*args)
        fut = asyncio.run_coroutine_threadsafe(guarded(), self._loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        except asyncio.TimeoutError:
            fut.cancel()
            raise BrowserError(f"Browser action timed out after {timeout}s")

    # --- lifecycle (browser thread) ---------------------------------------------------------------
    async def _page_for(self, customer_id: str, profile_dir: Path):
        if self._customer != customer_id:
            await self._close()
        if self._context is None:
            if self._pw is None:
                from playwright.async_api import async_playwright
                self._pw = await async_playwright().start()
            profile_dir.mkdir(parents=True, exist_ok=True)
            self._context = await self._pw.chromium.launch_persistent_context(
                # channel="chromium": full Chromium even when headless (not the stripped headless shell).
                user_data_dir=str(profile_dir), headless=self.s.browser_headless, channel="chromium",
                viewport={"width": 1280, "height": 900}, accept_downloads=False,
                args=["--disable-blink-features=AutomationControlled"])
            self._context.set_default_timeout(15_000)
            self._context.on("page", self._on_new_page)
            self._customer = customer_id
            self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()
            self._page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))
            self._elements = {}
            if self._idle_task is None:
                self._idle_task = asyncio.get_running_loop().create_task(self._idle_closer())
        if self._page is None or self._page.is_closed():
            self._page = await self._context.new_page()
        self._last_used = time.monotonic()
        return self._page

    def _on_new_page(self, page):
        self._page = page  # follow popups / target=_blank links
        page.on("dialog", lambda d: asyncio.ensure_future(d.dismiss()))

    async def _close(self):
        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
        self._context, self._page, self._customer, self._elements = None, None, None, {}

    async def _idle_closer(self):
        while True:
            await asyncio.sleep(15)
            if self._context and time.monotonic() - self._last_used > self.s.browser_idle_timeout:
                async with self._lock:
                    log.info("Closing idle browser")
                    await self._close()

    async def shutdown(self):
        if not self._loop:
            return

        async def stop():
            if self._idle_task:
                self._idle_task.cancel()
                self._idle_task = None
            await self._close()
            if self._pw:
                await self._pw.stop()
                self._pw = None
        try:
            await self._call(stop, timeout=20)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop = None

    # --- operations (called from the app loop) ---------------------------------------------------
    async def open(self, ctx, url: str) -> str:
        async def op():
            page = await self._page_for(ctx.customer_id, ctx.browser_profile_dir)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            except Exception as e:
                raise BrowserError(f"Could not open {url}: {e}")
            await self._settle(page)
            await self._dismiss_cookies(page)
            return f"Opened {page.url} — title: {await page.title()}"
        return await self._call(op)

    async def read(self, ctx, max_chars: int = 8000) -> str:
        async def op():
            page = await self._require_page(ctx)
            await self._settle(page)
            elements = await page.evaluate(ELEMENTS_JS)
            self._elements = {e["id"]: e for e in elements}
            text = await page.evaluate("() => document.body ? document.body.innerText : ''")
            text = text.strip()
            if len(text) > max_chars:
                text = text[:max_chars] + "\n…[page text truncated]"
            lines = [f"[{e['id']}] {e['tag']}{'/' + e['type'] if e['type'] else ''} "
                     f"{'(password) ' if e['password'] else ''}{e['label']!r}"
                     f"{' -> ' + e['href'] if e['href'] else ''}" for e in elements]
            return (f"URL: {page.url}\nTitle: {await page.title()}\n\n--- Page text ---\n{text}\n\n"
                    f"--- Interactive elements (use the number with browser_click / browser_type) ---\n"
                    + "\n".join(lines))
        return await self._call(op)

    def element(self, ctx, element_id: int) -> dict | None:
        if self._customer != ctx.customer_id:
            return None
        return self._elements.get(int(element_id))

    async def click(self, ctx, element_id: int) -> str:
        async def op():
            page = await self._require_page(ctx)
            loc = page.locator(f'[data-agent-id="{int(element_id)}"]')
            if await loc.count() == 0:
                raise BrowserError(f"Element {element_id} not found; call browser_read again.")
            await loc.first.click(timeout=10_000)
            await self._settle(page)
            return f"Clicked [{element_id}]. Now at {page.url} — {await page.title()}"
        return await self._call(op)

    async def type(self, ctx, element_id: int, text: str, submit: bool = False) -> str:
        async def op():
            page = await self._require_page(ctx)
            loc = page.locator(f'[data-agent-id="{int(element_id)}"]')
            if await loc.count() == 0:
                raise BrowserError(f"Element {element_id} not found; call browser_read again.")
            await loc.first.fill(text, timeout=10_000)
            if submit:
                await loc.first.press("Enter")
                await self._settle(page)
            return f"Typed into [{element_id}]{' and pressed Enter' if submit else ''}. Now at {page.url}"
        return await self._call(op)

    async def press(self, ctx, key: str) -> str:
        async def op():
            page = await self._require_page(ctx)
            await page.keyboard.press(key)
            await self._settle(page)
            return f"Pressed {key}. Now at {page.url}"
        return await self._call(op)

    async def focused_in_form(self, ctx) -> bool:
        async def op():
            page = await self._require_page(ctx)
            return await page.evaluate("() => { const a = document.activeElement; return !!(a && (a.closest('form') || "
                                       "['input','textarea'].includes(a.tagName.toLowerCase()))); }")
        try:
            return await self._call(op)
        except Exception:
            return True  # unknown -> treat as risky

    async def screenshot(self, ctx, path: Path, highlight: int | None = None) -> Path:
        async def op():
            page = await self._require_page(ctx)
            if highlight is not None:
                await page.evaluate(
                    "(id) => { const e = document.querySelector(`[data-agent-id=\"${id}\"]`);"
                    " if (e) { e.scrollIntoView({block: 'center'}); e.style.outline = '4px solid red'; } }",
                    int(highlight))
            path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(path))
            return path
        return await self._call(op)

    async def back(self, ctx) -> str:
        async def op():
            page = await self._require_page(ctx)
            await page.go_back()
            await self._settle(page)
            return f"Went back to {page.url}"
        return await self._call(op)

    async def fill_secret(self, ctx, element_id: int, secret: str):
        """Type a stored secret (password) without it ever passing through the model."""
        async def op():
            page = await self._require_page(ctx)
            await page.locator(f'[data-agent-id="{int(element_id)}"]').first.fill(secret, timeout=10_000)
        await self._call(op)

    async def current_url(self, ctx) -> str | None:
        async def op():
            return self._page.url if self._page and self._customer == ctx.customer_id else None
        return await self._call(op)

    async def close(self, ctx) -> str:
        async def op():
            if self._customer == ctx.customer_id:
                await self._close()
            return "Browser closed."
        return await self._call(op)

    # --- helpers (browser thread) ------------------------------------------------------------------
    async def _require_page(self, ctx):
        if self._customer != ctx.customer_id or self._page is None:
            raise BrowserError("No page open. Use browser_open first.")
        self._last_used = time.monotonic()
        return self._page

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


def click_is_risky(el: dict | None) -> bool:
    """Clicking something that submits, buys, sends, deletes or posts needs approval."""
    if el is None:
        return True  # unknown element: be safe
    label = (el.get("label") or "").lower()
    if any(w in label for w in RISKY_WORDS):
        return True
    if el["tag"] == "input" and el["type"] in ("submit", "image"):
        return True
    if el["tag"] == "button" and el.get("in_form") and el["type"] in ("", "submit"):
        return True
    return False
