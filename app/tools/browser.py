"""Model-friendly browser tools on top of browser/manager.py."""
import re
import time
from urllib.parse import urlparse

from app.browser.manager import BrowserError, click_is_risky
from app.core.google_auth import load_credential
from app.tools._web import BlockedURL, assert_public_url
from app.tools.base import Tool


# Fields whose form only looks something up.
LOOKUP_FIELD_RE = re.compile(r"search|pnr|booking ref|reference|confirmation (code|number)|tracking|track|"
                             r"flight (no|number)|order (id|number)|status|query|find|last name|surname", re.I)


def _mgr(ctx):
    return ctx.services.browser


def _shot_path(ctx, prefix):
    return ctx.safe_path(f"screens/{prefix}-{int(time.time() * 1000)}.png")


class _Browser(Tool):
    timeout = 120
    external = True

    def available(self, settings):
        return settings.browser_customers in ("owner", "all")

    def allowed_for(self, ctx):
        # Each customer gets their own browser (in their own sandbox by default); BROWSER_CUSTOMERS
        # limits who may use it at all.
        mode = ctx.services.settings.browser_customers
        if mode == "all":
            return True
        if mode == "owner":
            from app.util import normalize_phone
            owner = ctx.services.settings.owner_phone
            return bool(owner) and ctx.phone == normalize_phone(owner)
        return False

    async def run(self, ctx, **kw):
        if _mgr(ctx) is None:
            return "Error: the browser is not enabled on this agent."
        try:
            return await self.act(ctx, **kw)
        except BrowserError as e:
            return f"Error: {e}"
        except Exception as e:
            return f"Error: browser action failed: {type(e).__name__}: {str(e)[:300]}"


class BrowserOpen(_Browser):
    name = "browser_open"
    description = "Open a URL in the agent's own browser (keeps the user's logins). Then use browser_read."
    parameters = {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}
    risk = "read"

    async def act(self, ctx, url):
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        try:
            await assert_public_url(url)
        except BlockedURL as e:
            return f"Error: {e}"
        return await _mgr(ctx).open(ctx, url)


class BrowserRead(_Browser):
    name = "browser_read"
    description = "Read the current page: its text plus a numbered list of clickable/typeable elements."
    risk = "read"

    async def act(self, ctx):
        return await _mgr(ctx).read(ctx)


class BrowserClick(_Browser):
    name = "browser_click"
    description = ("Click an element by its number from browser_read. Clicks that submit, buy, send, "
                   "post or delete are shown to the user for approval first.")
    parameters = {"type": "object", "properties": {"element_id": {"type": "integer"}}, "required": ["element_id"]}
    risk = "read"

    async def risk_for(self, ctx, args):
        el = _mgr(ctx).element(ctx, args.get("element_id", -1)) if _mgr(ctx) else None
        return "high" if click_is_risky(el) else "read"

    def preview(self, args):
        return f"🖱️ Click [{args.get('element_id')}] in the browser (highlighted in red in the screenshot)."

    async def approval_attachment(self, ctx, args):
        try:
            return await _mgr(ctx).screenshot(ctx, _shot_path(ctx, "approval"), highlight=args.get("element_id"))
        except Exception:
            return None

    async def act(self, ctx, element_id):
        return await _mgr(ctx).click(ctx, element_id)


class BrowserType(_Browser):
    name = "browser_type"
    description = "Type text into an input by its number. submit=true also presses Enter (needs approval)."
    parameters = {"type": "object", "properties": {"element_id": {"type": "integer"}, "text": {"type": "string"},
                                                   "submit": {"type": "boolean", "default": False}},
                  "required": ["element_id", "text"]}
    risk = "read"

    async def risk_for(self, ctx, args):
        el = _mgr(ctx).element(ctx, args.get("element_id", -1)) if _mgr(ctx) else None
        if args.get("submit"):
            # Submitting a lookup (search box, PNR / tracking / booking reference, flight number) just
            # fetches information; submitting any other form (sign-in, payment, messages) needs approval.
            if el and not el.get("form_has_password") and (
                    el["type"] == "search" or LOOKUP_FIELD_RE.search(el.get("label") or "")):
                return "read"
            return "high"
        return "read"

    def preview(self, args):
        return f"⌨️ Type {args.get('text')!r} into [{args.get('element_id')}] and submit the form."

    async def approval_attachment(self, ctx, args):
        try:
            return await _mgr(ctx).screenshot(ctx, _shot_path(ctx, "approval"), highlight=args.get("element_id"))
        except Exception:
            return None

    async def act(self, ctx, element_id, text, submit=False):
        el = _mgr(ctx).element(ctx, element_id)
        if el and el.get("password"):
            return "Error: never type passwords yourself. Use browser_fill_login so the stored password is used."
        return await _mgr(ctx).type(ctx, element_id, text, bool(submit))


class BrowserPress(_Browser):
    name = "browser_press"
    description = "Press a keyboard key (Enter, Escape, Tab, PageDown, ...). Enter inside a form needs approval."
    parameters = {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}
    risk = "read"

    async def risk_for(self, ctx, args):
        if (args.get("key") or "").lower() == "enter" and _mgr(ctx):
            return "high" if await _mgr(ctx).focused_in_form(ctx) else "read"
        return "read"

    def preview(self, args):
        return f"⌨️ Press {args.get('key')} in the browser (this submits the form shown)."

    async def approval_attachment(self, ctx, args):
        try:
            return await _mgr(ctx).screenshot(ctx, _shot_path(ctx, "approval"))
        except Exception:
            return None

    async def act(self, ctx, key):
        return await _mgr(ctx).press(ctx, key)


class BrowserScreenshot(_Browser):
    name = "browser_screenshot"
    description = "Take a screenshot of the page. You see it if your model supports images; send_to_user also sends it to the user."
    parameters = {"type": "object", "properties": {"send_to_user": {"type": "boolean", "default": False}}}
    risk = "read"

    async def act(self, ctx, send_to_user=False):
        path = await _mgr(ctx).screenshot(ctx, _shot_path(ctx, "shot"))
        return {"text": f"Screenshot saved as files/{path.relative_to(ctx.files_dir).as_posix()}.",
                "image_path": str(path), "send_to_user": bool(send_to_user)}


class BrowserBack(_Browser):
    name = "browser_back"
    description = "Go back to the previous page."
    risk = "read"

    async def act(self, ctx):
        return await _mgr(ctx).back(ctx)


class BrowserClose(_Browser):
    name = "browser_close"
    description = "Close the browser when you're done."
    risk = "read"
    external = False

    async def act(self, ctx):
        return await _mgr(ctx).close(ctx)


class BrowserFillLogin(_Browser):
    name = "browser_fill_login"
    description = ("Fill the username and password fields on the current site from the user's saved logins "
                   "(you never see the password). Then click the sign-in button.")
    parameters = {"type": "object", "properties": {"username_element_id": {"type": "integer"},
                                                   "password_element_id": {"type": "integer"}},
                  "required": ["username_element_id", "password_element_id"]}
    risk = "low"
    external = False

    async def act(self, ctx, username_element_id, password_element_id):
        url = await _mgr(ctx).current_url(ctx)
        host = (urlparse(url).hostname or "") if url else ""
        creds = None
        parts = host.split(".")
        for i in range(len(parts) - 1):  # www.amazon.in -> amazon.in
            creds = load_credential(ctx, f"login:{'.'.join(parts[i:])}")
            if creds:
                break
        if not creds:
            return f"Error: no saved login for {host}. The user can add one with scripts/save_login.py."
        await _mgr(ctx).fill_secret(ctx, username_element_id, creds["username"])
        await _mgr(ctx).fill_secret(ctx, password_element_id, creds["password"])
        return f"Filled saved login for {host}."

    def notice(self, args):
        return "Used a saved login in the browser"
