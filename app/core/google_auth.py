"""Per-customer Google OAuth. Tokens are stored Fernet-encrypted in the customer's credentials table.

Flow: open http://localhost:8000/connect/google?token=ADMIN_TOKEN, pick the customer,
sign in with Google, done.
"""
import hashlib
import hmac
import html
import json
import secrets
import time
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.core.security import check_admin_token, is_local_request
from app.customers.store import CustomerContext
from app.util import now_iso

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/calendar.events",
]
SERVICE = "google"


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


class GoogleClient:
    """Authenticated Google API calls for one customer, refreshing the token as needed."""

    def __init__(self, ctx: CustomerContext, http: httpx.AsyncClient | None = None):
        self.ctx = ctx
        self.s = ctx.services.settings
        self.http = http or getattr(ctx.services, "google_http", None) or httpx.AsyncClient(timeout=30)

    async def token(self) -> str:
        creds = load_credential(self.ctx, SERVICE)
        if not creds:
            raise GoogleNotConnected(
                f"Google isn't connected for this user. Open {self.s.public_base_url}/connect/google on the agent PC.")
        if creds.get("expires_at", 0) - 60 > time.time():
            return creds["access_token"]
        r = await self.http.post(TOKEN_URL, data={
            "client_id": self.s.google_client_id, "client_secret": self.s.google_client_secret,
            "refresh_token": creds["refresh_token"], "grant_type": "refresh_token"})
        if r.is_error:
            raise GoogleNotConnected(f"Google token refresh failed ({r.status_code}); reconnect at /connect/google.")
        new = r.json()
        creds["access_token"] = new["access_token"]
        creds["expires_at"] = time.time() + new.get("expires_in", 3600)
        save_credential(self.ctx, SERVICE, creds)
        return creds["access_token"]

    async def request(self, method: str, url: str, **kw) -> dict:
        headers = {"Authorization": f"Bearer {await self.token()}"}
        r = await self.http.request(method, url, headers=headers, **kw)
        if r.status_code == 204:
            return {}
        if r.is_error:
            raise RuntimeError(f"Google API error {r.status_code}: {r.text[:300]}")
        return r.json()


# --- OAuth routes -----------------------------------------------------------------------
def _sign_state(secret: str, customer_id: str) -> str:
    payload = f"{customer_id}.{int(time.time())}.{secrets.token_hex(4)}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def _check_state(secret: str, state: str, max_age=900) -> str | None:
    try:
        cid, ts, nonce, sig = state.split(".")
    except ValueError:
        return None
    good = hmac.new(secret.encode(), f"{cid}.{ts}.{nonce}".encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(good, sig) or time.time() - int(ts) > max_age:
        return None
    return cid


def build_router(services) -> APIRouter:
    router = APIRouter()
    s = services.settings
    redirect_uri = "http://localhost:%d/connect/google/callback" % s.port

    def local_only(request: Request):
        if not is_local_request(request.client.host if request.client else None, request.headers):
            raise HTTPException(403, "Open this on the agent PC (localhost).")

    @router.get("/connect/google", response_class=HTMLResponse)
    async def connect(request: Request, customer: str | None = None, token: str | None = None):
        local_only(request)
        if not check_admin_token(s.admin_token, token):
            raise HTTPException(403, "Add ?token=ADMIN_TOKEN")
        if not s.google_configured:
            return "<p>Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET in .env first (see README).</p>"
        if not services.crypto:
            return "<p>Set ENCRYPTION_KEY in .env first (run scripts/setup.py).</p>"
        if not customer:
            links = "".join(
                f'<li><a href="/connect/google?token={html.escape(token)}&customer={c.id}">{html.escape(c.name)} '
                f'({c.phone_e164})</a></li>' for c in services.registry.list_customers())
            return f"<h3>Connect Google for which customer?</h3><ul>{links}</ul>"
        if not services.registry.get(customer):
            raise HTTPException(404, "Unknown customer")
        params = {"client_id": s.google_client_id, "redirect_uri": redirect_uri, "response_type": "code",
                  "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
                  "state": _sign_state(s.admin_token, customer)}
        return RedirectResponse(f"{AUTH_URL}?{urlencode(params)}")

    @router.get("/connect/google/callback", response_class=HTMLResponse)
    async def callback(request: Request, state: str = "", code: str = "", error: str = ""):
        local_only(request)
        if error:
            return f"<p>Google said: {html.escape(error)}</p>"
        cid = _check_state(s.admin_token, state)
        customer = services.registry.get(cid) if cid else None
        if not customer:
            raise HTTPException(400, "Invalid or expired state; start again.")
        async with httpx.AsyncClient(timeout=30) as client:
            r = await client.post(TOKEN_URL, data={
                "code": code, "client_id": s.google_client_id, "client_secret": s.google_client_secret,
                "redirect_uri": redirect_uri, "grant_type": "authorization_code"})
        if r.is_error:
            return f"<p>Token exchange failed: {html.escape(r.text[:300])}</p>"
        tok = r.json()
        if "refresh_token" not in tok:
            return "<p>Google didn't return a refresh token. Remove the app at myaccount.google.com/permissions and retry.</p>"
        ctx = services.context(customer)
        save_credential(ctx, SERVICE, {"access_token": tok["access_token"], "refresh_token": tok["refresh_token"],
                                       "expires_at": time.time() + tok.get("expires_in", 3600)})
        return f"<h3>✅ Google connected for {html.escape(customer.name)}.</h3><p>You can close this tab.</p>"

    return router
