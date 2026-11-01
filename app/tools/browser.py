"""Model-friendly browser tools on top of browser/manager.py."""
import re
import time
from urllib.parse import urlparse

from app.browser.live import LIVE_MINUTES, make_link
from app.browser.manager import BrowserError, click_is_risky
from app.core.vault import find_info, find_login
from app.tools._web import BlockedURL, assert_public_url
from app.tools.base import Tool


OTP_MINUTES = 10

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
        found = find_login(ctx, host) if ctx.services.crypto else None
        if not found:
            return (f"Error: no saved login for {host or 'this page'}. Call vault_link with site={host!r} so they save "
                    "it on the secure page (never in chat), or browser_show_user so they sign in themselves.")
        domain, creds = found
        el = _mgr(ctx).element(ctx, password_element_id)
        if el is not None and not el.get("password"):
            return "Error: that isn't a password box. browser_read again and give the password field's number."
        await _mgr(ctx).fill_secret(ctx, username_element_id, creds["username"])
        await _mgr(ctx).fill_secret(ctx, password_element_id, creds["password"])
        return f"Filled the saved login for {domain}. Now click the sign-in button."

    def notice(self, args):
        return "Used a saved login from your vault"


class BrowserFillInfo(_Browser):
    name = "browser_fill_info"
    description = ("Type one of the user's saved private details (from vault_list, e.g. 'PAN number', 'Home address') "
                   "into an input by its number. You never see the value.")
    parameters = {"type": "object", "properties": {"element_id": {"type": "integer"},
                                                   "label": {"type": "string", "description": "Label from vault_list"}},
                  "required": ["element_id", "label"]}
    risk = "read"
    external = False

    async def act(self, ctx, element_id, label):
        item = find_info(ctx, label) if ctx.services.crypto else None
        if not item:
            return (f"Error: no saved detail called {label!r}. vault_list shows what's saved; vault_link lets them "
                    "add it privately.")
        el = _mgr(ctx).element(ctx, element_id)
        if el is None:
            return "Error: element not found; call browser_read again."
        if el.get("password"):
            return "Error: that's a password box; use browser_fill_login."
        await _mgr(ctx).fill_secret(ctx, element_id, item["value"])
        return f"Typed their saved {item.get('label') or label} into [{element_id}]."


class BrowserShowUser(_Browser):
    name = "browser_show_user"
    description = ("Send the user a live link to the page open in your browser, for a step only a person should do: "
                   "a CAPTCHA / 'verify you're human', or signing in themselves (e.g. 'Sign in with Google', or a site "
                   "with no saved login). They tap and type on the page, then press Done and you're told to carry on. "
                   "Put the link in your reply and stop.")
    parameters = {"type": "object", "properties": {"reason": {
        "type": "string", "description": "What they need to do there, e.g. 'Solve the captcha on naukri.com'"}},
        "required": ["reason"]}
    risk = "read"
    external = False

    async def act(self, ctx, reason):
        if not await _mgr(ctx).current_url(ctx):
            return "Error: no page is open. Open the page with browser_open first."
        link = make_link(ctx.services, ctx.customer_id, reason)
        _mgr(ctx).hold(ctx, LIVE_MINUTES * 60)
        return (f"Send them this link (works for {LIVE_MINUTES} minutes): {link}\n"
                "In one or two short lines, say what to do there and to press Done when finished. Then stop and wait.")


class AskForCode(_Browser):
    name = "ask_for_code"
    description = ("A site sent the user a one-time code (OTP / verification code): give the number of the code box "
                   "from browser_read. They send the code on WhatsApp, it's typed into that box for you (you never see "
                   "it), then you're told to carry on.")
    parameters = {"type": "object", "properties": {
        "element_id": {"type": "integer", "description": "The code box (the first one, if it's split into boxes)"},
        "site": {"type": "string", "description": "e.g. naukri.com"}},
        "required": ["element_id"]}
    risk = "read"
    external = False

    async def act(self, ctx, element_id, site=""):
        el = _mgr(ctx).element(ctx, element_id)
        if el is None:
            return "Error: element not found; call browser_read again."
        if el.get("password"):
            return "Error: that's a password box, not a code box."
        ctx.services.registry.update_settings(ctx.customer_id, {"otp_wait": {
            "element_id": int(element_id), "exp": time.time() + OTP_MINUTES * 60, "site": (site or "")[:80]}})
        _mgr(ctx).hold(ctx, OTP_MINUTES * 60)
        return (f"Waiting for the code (for {OTP_MINUTES} minutes). Tell them in one short line to send the code "
                f"{site or 'the site'} just sent them, then stop.")
