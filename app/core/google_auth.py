"""Per-user Google sign-in ("Continue with Google"), like connecting an app on a website.

Flow: the user asks for something Google-y -> the agent calls connect_account -> they get a one-time link
(PUBLIC_BASE_URL/connect/google?link=...) -> they pick what to share and sign in with Google -> the
callback stores their tokens Fernet-encrypted in THEIR agent.db and tells them on WhatsApp.

Links are HMAC-signed, expire after LINK_MINUTES and work once. The admin can still connect someone
from the PC: http://localhost:8000/connect/google?token=ADMIN_TOKEN
"""
import base64
import hashlib
import hmac
import html
import json
import logging
import secrets
import time
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.security import check_admin_token, is_local_request
from app.core.tasks_util import spawn
from app.customers.store import CustomerContext
from app.tools.base import Tool
from app.util import now_iso

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
BASE_SCOPES = ["openid", "email"]
# What a user can choose to share: key -> (label, what the assistant can do, scopes)
SERVICES = {
    "gmail": ("Gmail", "search and read your email, draft replies, send (only after you say yes)", [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/gmail.send"]),
    "calendar": ("Calendar", "see your events and add new ones", ["https://www.googleapis.com/auth/calendar.events"]),
    "tasks": ("Tasks", "your to-do lists and quick notes", ["https://www.googleapis.com/auth/tasks"]),
    "drive": ("Drive", "find and read your files and Docs (read-only)", ["https://www.googleapis.com/auth/drive.readonly"]),
}
SERVICE = "google"  # row name in the credentials table
LINK_MINUTES = 30


class GoogleNotConnected(RuntimeError):
    pass


def save_credential(ctx: CustomerContext, service: str, data: dict):
    blob = ctx.services.crypto.encrypt(json.dumps(data))
    ctx.db.execute(
        "INSERT INTO credentials (service, encrypted_blob, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(service) DO UPDATE SET encrypted_blob = excluded.encrypted_blob, updated_at = excluded.updated_at",
        (service, blob, now_iso()))


def load_credential(ctx: CustomerContext, service: str) -> dict | None:
    row = ctx.db.one("SELECT encrypted_blob FROM credentials WHERE service = ?", (service,))
    if not row or not ctx.services.crypto:
        return None
    return json.loads(ctx.services.crypto.decrypt(row["encrypted_blob"]))


def connection(services, customer_id: str) -> dict:
    """{"email": ..., "services": [...]} for a connected user, else {}. Stored unencrypted (no secrets)."""
    c = services.registry.get(customer_id)
    return (c.settings.get("google") or {}) if c else {}


NOT_CONNECTED = "Google isn't connected for this user. Call connect_account to send them a secure sign-in link."


class GoogleClient:
    """Authenticated Google API calls for one customer, refreshing the token as needed."""

    def __init__(self, ctx: CustomerContext, http: httpx.AsyncClient | None = None):
        self.ctx = ctx
        self.s = ctx.services.settings
        self.http = http or getattr(ctx.services, "google_http", None) or httpx.AsyncClient(timeout=30)

    async def token(self) -> str:
        creds = load_credential(self.ctx, SERVICE)
        if not creds:
            raise GoogleNotConnected(NOT_CONNECTED)
        if creds.get("expires_at", 0) - 60 > time.time():
            return creds["access_token"]
        r = await self.http.post(TOKEN_URL, data={
            "client_id": self.s.google_client_id, "client_secret": self.s.google_client_secret,
            "refresh_token": creds["refresh_token"], "grant_type": "refresh_token"})
        if r.is_error:
            raise GoogleNotConnected(f"Their Google access expired or was removed ({r.status_code}). "
                                     "Call connect_account to send them a new sign-in link.")
        new = r.json()
        creds["access_token"] = new["access_token"]
        creds["expires_at"] = time.time() + new.get("expires_in", 3600)
        save_credential(self.ctx, SERVICE, creds)
        return creds["access_token"]

    async def request(self, method: str, url: str, raw: bool = False, **kw):
        headers = {"Authorization": f"Bearer {await self.token()}"}
        r = await self.http.request(method, url, headers=headers, **kw)
        if r.status_code == 204:
            return {}
        if r.status_code == 403 and "insufficient" in r.text.lower():
            raise GoogleNotConnected("They didn't give access to this part of their Google account. "
                                     "Call connect_account to send a link where they can tick it.")
        if r.is_error:
            raise RuntimeError(f"Google API error {r.status_code}: {r.text[:300]}")
        return r.content if raw else r.json()


class GoogleTool(Tool):
    """Base for Gmail/Calendar/Tasks/Drive tools: only shown to users who connected that service."""
    needs = ""  # key in SERVICES
    timeout = 45

    def available(self, settings):
        return settings.google_configured

    def allowed_for(self, ctx):
        return self.needs in connection(ctx.services, ctx.customer_id).get("services", [])

    async def run(self, ctx, **kw):
        try:
            return await self.call(ctx, GoogleClient(ctx), **kw)
        except GoogleNotConnected as e:
            return f"Error: {e}"

    async def call(self, ctx, g, **kw):
        raise NotImplementedError


# --- links ---------------------------------------------------------------------------
def _sig(secret: str, *parts) -> str:
    return hmac.new(secret.encode(), "|".join(map(str, parts)).encode(), hashlib.sha256).hexdigest()[:32]


def redirect_uri(settings) -> str:
    base = settings.public_base_url if settings.public_base_url.startswith("https://") else f"http://localhost:{settings.port}"
    return f"{base}/connect/google/callback"


def make_link(services, customer_id: str, want: list[str] | None = None) -> str:
    """A one-time sign-in link for this user. Making a new one cancels the previous one."""
    s = services.settings
    nonce, exp = secrets.token_urlsafe(12), int(time.time()) + LINK_MINUTES * 60
    want = [w for w in (want or []) if w in SERVICES] or list(SERVICES)
    services.registry.update_settings(customer_id, {"google_link": {"nonce": nonce, "exp": exp, "want": want}})
    token = f"{customer_id}.{nonce}.{exp}.{_sig(s.admin_token, 'link', customer_id, nonce, exp)}"
    base = s.public_base_url if s.public_base_url.startswith("https://") else f"http://localhost:{s.port}"
    return f"{base}/connect/google?link={token}"


def _check_link(services, token: str):
    """-> (customer, pending link dict) if the link is genuine, current and unused, else None."""
    try:
        cid, nonce, exp, sig = token.split(".")
        exp = int(exp)
    except (ValueError, AttributeError):
        return None
    if not hmac.compare_digest(sig, _sig(services.settings.admin_token, "link", cid, nonce, exp)) or exp < time.time():
        return None
    c = services.registry.get(cid)
    pending = (c.settings.get("google_link") or {}) if c else {}
    if not c or c.status != "active" or not hmac.compare_digest(pending.get("nonce", ""), nonce):
        return None
    return c, pending


def _mask(phone: str) -> str:
    return phone[:3] + " ••••• " + phone[-4:] if len(phone) > 7 else phone


def _id_token_email(id_token: str | None) -> str:
    """Email from the id_token we just got straight from Google's token endpoint over TLS."""
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "==="))["email"]
    except Exception:
        return ""


async def disconnect(ctx: CustomerContext, http: httpx.AsyncClient | None = None) -> bool:
    creds = load_credential(ctx, SERVICE)
    if creds:
        try:
            client = http or getattr(ctx.services, "google_http", None) or httpx.AsyncClient(timeout=15)
            await client.post(REVOKE_URL, data={"token": creds.get("refresh_token") or creds.get("access_token")})
        except httpx.HTTPError:
            pass  # deleting our copy is what matters
        ctx.db.execute("DELETE FROM credentials WHERE service = ?", (SERVICE,))
    had = bool(creds) or bool(connection(ctx.services, ctx.customer_id))
    ctx.services.registry.update_settings(ctx.customer_id, {"google": None, "google_link": None})
    return had


# --- pages ---------------------------------------------------------------------------
PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect Google</title><style>
:root {{ --bg:#f0f2f5; --card:#fff; --text:#111b21; --muted:#667781; --accent:#00a884; --line:#e9edef; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0b141a; --card:#1f2c34; --text:#e9edef; --muted:#8696a0; --line:#2a3942; }} }}
body {{ margin:0; background:var(--bg); color:var(--text); font:16px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
main {{ max-width:440px; margin:0 auto; padding:28px 16px; }}
.card {{ background:var(--card); border-radius:14px; padding:22px; box-shadow:0 1px 3px rgba(0,0,0,.08); }}
h1 {{ font-size:21px; margin:0 0 4px; }} .muted {{ color:var(--muted); font-size:14px; }}
label {{ display:flex; gap:12px; padding:12px 0; border-top:1px solid var(--line); cursor:pointer; }}
label:first-of-type {{ border-top:0; }} input[type=checkbox] {{ width:20px; height:20px; accent-color:var(--accent); flex:none; margin-top:2px; }}
button {{ width:100%; margin-top:16px; padding:13px; border:0; border-radius:24px; background:var(--accent); color:#fff; font-size:16px; font-weight:600; cursor:pointer; }}
.ok {{ font-size:44px; }} ul {{ padding-left:20px; }}
</style></head><body><main><div class="card">{body}</div></main></body></html>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(body=body), status_code=status)


def _expired() -> HTMLResponse:
    return _page("<h1>This link has expired</h1><p class='muted'>Sign-in links work once, for "
                 f"{LINK_MINUTES} minutes. Ask your assistant on WhatsApp for a new one.</p>", 400)


def build_router(services) -> APIRouter:
    router = APIRouter()
    s = services.settings

    def ready() -> str | None:
        if not s.google_configured:
            return "Google sign-in isn't set up on this assistant yet (GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET)."
        if not services.crypto:
            return "ENCRYPTION_KEY isn't set, so tokens can't be stored safely."
        return None

    @router.get("/connect/google", response_class=HTMLResponse)
    async def connect(request: Request, link: str = "", customer: str | None = None, token: str | None = None):
        if problem := ready():
            return _page(f"<h1>Not available</h1><p class='muted'>{html.escape(problem)}</p>", 503)
        if not link:  # admin, on the PC: pick a user and get their link
            if not is_local_request(request.client.host if request.client else None, request.headers) \
                    or not check_admin_token(s.admin_token, token):
                return _expired()
            if customer and services.registry.get(customer):
                return RedirectResponse(make_link(services, customer))
            items = "".join(f'<li><a href="/connect/google?token={html.escape(token)}&customer={c.id}">'
                            f'{html.escape(c.name)}</a> <span class="muted">{c.phone_e164}</span></li>'
                            for c in services.registry.list_customers())
            return _page(f"<h1>Connect Google for…</h1><ul>{items}</ul>")
        found = _check_link(services, link)
        if not found:
            return _expired()
        c, pending = found
        have = set(connection(services, c.id).get("services", []))
        boxes = "".join(
            f'<label><input type="checkbox" name="s" value="{k}" {"checked" if k in pending["want"] or k in have else ""}>'
            f'<span><b>{label}</b><br><span class="muted">{what}</span></span></label>'
            for k, (label, what, _) in SERVICES.items())
        return _page(
            f"<h1>Connect your Google account</h1>"
            f"<p class='muted'>For <b>{html.escape(c.name)}</b>'s WhatsApp assistant ({_mask(c.phone_e164)}). "
            f"If that isn't you, close this page.</p>"
            f"<form method='get' action='/connect/google/start'><input type='hidden' name='link' value='{html.escape(link)}'>"
            f"{boxes}<button>Continue with Google</button></form>"
            f"<p class='muted'>Only this assistant can use it, only for you. Emails are never sent without you saying "
            f"yes. Disconnect any time by telling it “disconnect Google”.</p>")

    @router.get("/connect/google/start")
    async def start(request: Request, link: str = ""):
        found = _check_link(services, link)
        if ready() or not found:
            return _expired()
        c, pending = found
        chosen = [k for k in request.query_params.getlist("s") if k in SERVICES]
        if not chosen:
            return _page("<h1>Pick at least one</h1><p class='muted'>Go back and tick what to share.</p>", 400)
        verifier = secrets.token_urlsafe(48)
        services.registry.update_settings(c.id, {"google_link": {**pending, "verifier": verifier, "chosen": chosen}})
        scopes = BASE_SCOPES + [sc for k in chosen for sc in SERVICES[k][2]]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        params = {"client_id": s.google_client_id, "redirect_uri": redirect_uri(s), "response_type": "code",
                  "scope": " ".join(scopes), "access_type": "offline", "prompt": "consent",
                  "include_granted_scopes": "true", "state": link,
                  "code_challenge": challenge, "code_challenge_method": "S256"}
        return RedirectResponse(f"{AUTH_URL}?{urlencode(params)}")

    @router.get("/connect/google/callback", response_class=HTMLResponse)
    async def callback(state: str = "", code: str = "", error: str = ""):
        found = _check_link(services, state)
        if ready() or not found or not found[1].get("verifier"):
            return _expired()
        c, pending = found
        services.registry.update_settings(c.id, {"google_link": None})  # one use only
        if error or not code:
            return _page("<h1>Not connected</h1><p class='muted'>Nothing was shared. You can ask your assistant "
                         "for a new link any time.</p>")
        http = getattr(services, "google_http", None) or httpx.AsyncClient(timeout=30)
        r = await http.post(TOKEN_URL, data={
            "code": code, "client_id": s.google_client_id, "client_secret": s.google_client_secret,
            "redirect_uri": redirect_uri(s), "grant_type": "authorization_code", "code_verifier": pending["verifier"]})
        if r.is_error:
            log.warning("Google token exchange failed for %s: %s", c.id, r.text[:300])
            return _page("<h1>Something went wrong</h1><p class='muted'>Google didn't accept the sign-in. "
                         "Ask your assistant for a new link and try again.</p>", 502)
        tok = r.json()
        ctx = services.context(c)
        old = load_credential(ctx, SERVICE) or {}
        refresh = tok.get("refresh_token") or old.get("refresh_token")
        if not refresh:
            return _page("<h1>Almost</h1><p class='muted'>Google didn't give long-term access. Remove this app at "
                         "myaccount.google.com/permissions, then use a new link.</p>", 400)
        granted = set(tok.get("scope", "").split())
        got = [k for k, (_, _, scopes) in SERVICES.items() if set(scopes) <= granted]
        email = _id_token_email(tok.get("id_token")) or connection(services, c.id).get("email", "")
        save_credential(ctx, SERVICE, {"access_token": tok["access_token"], "refresh_token": refresh,
                                       "expires_at": time.time() + tok.get("expires_in", 3600)})
        services.registry.update_settings(c.id, {"google": {"email": email, "services": got, "connected_at": now_iso()}})
        log.info("Google connected for %s: %s", c.id, ", ".join(got) or "nothing")
        spawn(_tell_user(services, c, email, got), "google-connected")
        names = ", ".join(SERVICES[k][0] for k in got) or "nothing"
        return _page(f"<div class='ok'>✅</div><h1>Connected</h1><p>{html.escape(email)}: <b>{names}</b>.</p>"
                     "<p class='muted'>You can close this and go back to WhatsApp.</p>")

    return router


async def _tell_user(services, customer, email: str, got: list[str]):
    names = ", ".join(SERVICES[k][0] for k in got)
    if got:
        text = (f"✅ Your Google account ({email}) is connected: {names}. "
                "Try “any important emails today?” Not you? Say “disconnect Google”.")
    else:
        text = "Google sign-in finished, but nothing was shared. Ask me for a new link if you want to try again."
    ctx = services.context(customer)
    ctx.db.insert("INSERT INTO messages (role, content, created_at) VALUES ('assistant', ?, ?)", (text, now_iso()))
    try:
        await services.channel_for(customer).send_text(customer.phone_e164, text)
    except Exception:
        log.exception("Couldn't tell %s that Google is connected", customer.id)
