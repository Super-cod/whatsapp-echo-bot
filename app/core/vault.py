"""The vault: a user's saved website logins and private details, kept encrypted in THEIR agent.db.

Passwords never go through chat or the model. The agent calls vault_link -> the user gets a one-time link
(PUBLIC_BASE_URL/vault?link=...) -> on that page they add, change or delete logins (site, username, password)
and details (e.g. "Home address", "PAN number") -> pressing Done tells the agent to carry on.

While browsing, browser_fill_login / browser_fill_info type the saved values straight into the page; the
model only ever sees site names and labels, never a password or a detail's value.

Rows live in the existing credentials table: "login:<domain>" -> {"username", "password"} and
"info:<key>" -> {"label", "value"}. Links are HMAC-signed, per user, expire after VAULT_MINUTES and stop
working once they press Done (or a newer link is made).
"""
import hmac
import html
import json
import logging
import re
import secrets
import time
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse

from app.core.google_auth import PAGE, _mask, _sig, load_credential, save_credential
from app.customers.store import CustomerContext

log = logging.getLogger(__name__)

VAULT_MINUTES = 15
SETTING = "vault_link"
LOGIN, INFO = "login:", "info:"
MAX_LEN = 500
_DOMAIN_RE = re.compile(r"^(?=.{3,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


# --- storage ---------------------------------------------------------------------------
def clean_domain(site: str) -> str:
    """'https://www.Amazon.in/login' -> 'amazon.in'. '' if it isn't a plausible domain."""
    site = (site or "").strip().lower()
    host = urlparse(site if "://" in site else "https://" + site).hostname or ""
    host = host.removeprefix("www.")
    return host if _DOMAIN_RE.match(host) else ""


def info_key(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (label or "").lower()).strip("_")[:60]


def find_login(ctx: CustomerContext, host: str) -> tuple[str, dict] | None:
    """Saved login for this host or a parent domain (www.amazon.in -> amazon.in)."""
    parts = (host or "").lower().split(".")
    for i in range(len(parts) - 1):
        domain = ".".join(parts[i:])
        creds = load_credential(ctx, LOGIN + domain)
        if creds:
            return domain, creds
    return None


def find_info(ctx: CustomerContext, label: str) -> dict | None:
    return load_credential(ctx, INFO + info_key(label)) if info_key(label) else None


def listing(ctx: CustomerContext) -> dict:
    """What's saved, without any secret: {"logins": [{"site", "username", "updated"}], "info": [{"key", "label"}]}.
    Usernames are shown on the vault page only; the model gets sites and labels."""
    out = {"logins": [], "info": []}
    if not ctx.services.crypto:
        return out
    rows = ctx.db.all("SELECT service, updated_at FROM credentials WHERE service LIKE 'login:%' "
                      "OR service LIKE 'info:%' ORDER BY service")
    for r in rows:
        try:
            data = load_credential(ctx, r["service"]) or {}
        except RuntimeError:
            continue  # encrypted with an old key; can't use it
        if r["service"].startswith(LOGIN):
            out["logins"].append({"site": r["service"][len(LOGIN):], "username": data.get("username", ""),
                                  "updated": r["updated_at"][:10]})
        else:
            out["info"].append({"key": r["service"][len(INFO):], "label": data.get("label", "")})
    return out


def delete_item(ctx: CustomerContext, service: str) -> bool:
    return ctx.db.execute("DELETE FROM credentials WHERE service = ?", (service,)).rowcount > 0


# --- links -----------------------------------------------------------------------------
def _base(s) -> str:
    return s.public_base_url if s.public_base_url.startswith("https://") else f"http://localhost:{s.port}"


def make_link(services, customer_id: str, reason: str = "", site: str = "") -> str:
    """A link to this user's vault page. Making a new one cancels the previous one."""
    s = services.settings
    nonce, exp = secrets.token_urlsafe(16), int(time.time()) + VAULT_MINUTES * 60
    services.registry.update_settings(customer_id, {SETTING: {
        "nonce": nonce, "exp": exp, "reason": (reason or "")[:200], "site": clean_domain(site), "changes": []}})
    token = f"{customer_id}.{nonce}.{exp}.{_sig(s.admin_token, 'vault', customer_id, nonce, exp)}"
    return f"{_base(s)}/vault?link={token}"


def check_link(services, token: str):
    """-> (customer, pending dict) if the link is genuine, current and not finished, else None."""
    try:
        cid, nonce, exp, sig = token.split(".")
        exp = int(exp)
    except (ValueError, AttributeError):
        return None
    if not hmac.compare_digest(sig, _sig(services.settings.admin_token, "vault", cid, nonce, exp)) \
            or exp < time.time():
        return None
    c = services.registry.get(cid)
    pending = (c.settings.get(SETTING) or {}) if c else {}
    if not c or c.status != "active" or not hmac.compare_digest(pending.get("nonce", ""), nonce):
        return None
    return c, pending


# --- page ------------------------------------------------------------------------------
VAULT_BODY = """<h1>🔐 Your vault</h1>
<p class="muted">For <b>{name}</b>'s WhatsApp assistant ({phone}). If that isn't you, close this page.</p>
{reason}
<div id="list"></div>
<h2>Add a login</h2>
<form id="login" autocomplete="off">
<input name="site" placeholder="Website, e.g. amazon.in" value="{site}" required autocapitalize="off">
<input name="username" placeholder="Username or email" required autocapitalize="off" autocomplete="off">
<div class="pw"><input name="password" type="password" placeholder="Password" required autocomplete="new-password">
<button type="button" class="ghost" id="show">Show</button></div>
<button>Save login</button></form>
<h2>Add a detail</h2>
<form id="info" autocomplete="off">
<input name="label" placeholder="What it is, e.g. Home address, PAN number" required>
<textarea name="value" placeholder="The detail" rows="2" required></textarea>
<button>Save detail</button></form>
<p id="note" class="muted" role="status"></p>
<button id="done">Done, back to WhatsApp</button>
<p class="muted">Saved encrypted, only for you. Your assistant types these into websites for you but never sees
your passwords or details, and they never appear in the chat. This link works for {minutes} minutes.</p>
<script>
const link = {link_json};
const note = document.getElementById('note'), list = document.getElementById('list');
const esc = s => s.replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
function gone() {{ document.querySelector('.card').innerHTML =
  '<h1>This link has finished</h1><p class="muted">Ask your assistant on WhatsApp for a new vault link.</p>'; }}
async function call(path, body) {{
  const r = await fetch('/vault/' + path + '?link=' + encodeURIComponent(link), {{method: 'POST',
    headers: {{'content-type': 'application/json'}}, body: JSON.stringify(body || {{}})}});
  if (r.status === 410) {{ gone(); throw new Error('gone'); }}
  const j = await r.json(); if (!r.ok) {{ note.textContent = j.error || 'Something went wrong'; throw new Error(); }}
  return j;
}}
function render(v) {{
  const rows = [
    ...v.logins.map(l => `<div class="row"><span><b>${{esc(l.site)}}</b><br><span class="muted">${{esc(l.username)}}
      · password saved</span></span><button class="ghost" data-del="login:${{esc(l.site)}}">Delete</button></div>`),
    ...v.info.map(i => `<div class="row"><span><b>${{esc(i.label)}}</b><br><span class="muted">saved</span></span>
      <button class="ghost" data-del="info:${{esc(i.key)}}">Delete</button></div>`)];
  list.innerHTML = rows.length ? '<h2>Saved</h2>' + rows.join('') : '<p class="muted">Nothing saved yet.</p>';
  list.querySelectorAll('[data-del]').forEach(b => b.onclick = async () => {{
    try {{ render(await call('delete', {{item: b.dataset.del}})); note.textContent = 'Deleted.'; }} catch (e) {{}}
  }});
}}
render({items_json});
document.getElementById('show').onclick = e => {{
  const p = document.querySelector('[name=password]'); p.type = p.type === 'password' ? 'text' : 'password';
  e.target.textContent = p.type === 'password' ? 'Show' : 'Hide';
}};
for (const id of ['login', 'info']) document.getElementById(id).onsubmit = async e => {{
  e.preventDefault(); const f = e.target;
  try {{
    render(await call('save', {{kind: id, ...Object.fromEntries(new FormData(f))}}));
    f.reset(); note.textContent = '✅ Saved.';
  }} catch (err) {{}}
}};
document.getElementById('done').onclick = async () => {{
  try {{ await call('done'); }} catch (e) {{}}
  document.querySelector('.card').innerHTML = '<div class="ok">✅</div><h1>All set</h1>' +
    '<p class="muted">Your assistant is carrying on. You can close this and go back to WhatsApp.</p>';
}};
</script>"""

EXTRA_CSS = """<style>
h2 { font-size:16px; margin:22px 0 8px; }
input, textarea { width:100%; box-sizing:border-box; margin:5px 0; padding:11px; border:1px solid var(--line);
  border-radius:8px; background:var(--bg); color:var(--text); font:inherit; font-size:16px; }
.pw { display:flex; gap:6px; align-items:center; } .pw input { flex:1; }
.row { display:flex; justify-content:space-between; align-items:center; gap:10px; padding:10px 0;
  border-top:1px solid var(--line); word-break:break-word; }
button.ghost { width:auto; margin:0; padding:8px 12px; background:transparent; color:var(--text);
  border:1px solid var(--line); font-size:14px; font-weight:500; flex:none; }
#done { margin-top:22px; }
</style>"""

HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                      "connect-src 'self'; form-action 'none'; frame-ancestors 'none'"}


def _vault_page(body: str, status: int = 200) -> HTMLResponse:
    page = PAGE.format(body=body).replace("<title>Connect Google</title>", "<title>Your vault</title>")
    return HTMLResponse(page.replace("</head>", EXTRA_CSS + "</head>", 1), status_code=status, headers=HEADERS)


def _gone() -> HTMLResponse:
    return _vault_page("<h1>This link has finished</h1><p class='muted'>Vault links work for "
                       f"{VAULT_MINUTES} minutes, until you press Done. Ask your assistant on WhatsApp for a new one.</p>",
                       410)


def build_router(services) -> APIRouter:
    router = APIRouter()

    def found_or_none(link: str):
        found = check_link(services, link)
        if not found or not services.crypto:
            return None
        c, pending = found
        return c, pending, services.context(c)

    def note_change(c, pending, change: str):
        changes = (pending.get("changes") or [])[-19:] + [change]
        services.registry.update_settings(c.id, {SETTING: {**pending, "changes": changes}})

    @router.get("/vault", response_class=HTMLResponse)
    async def vault(link: str = ""):
        if not services.crypto:
            return _vault_page("<h1>Not available</h1><p class='muted'>The vault isn't set up on this assistant "
                               "yet (ENCRYPTION_KEY).</p>", 503)
        found = found_or_none(link)
        if not found:
            return _gone()
        c, pending, ctx = found
        reason = f"<p><b>{html.escape(pending['reason'])}</b></p>" if pending.get("reason") else ""
        body = VAULT_BODY.format(
            name=html.escape(c.name), phone=_mask(c.phone_e164), reason=reason,
            site=html.escape(pending.get("site") or ""), minutes=VAULT_MINUTES,
            link_json=json.dumps(link), items_json=json.dumps(listing(ctx)).replace("</", "<\\/"))
        return _vault_page(body)

    @router.post("/vault/save")
    async def save(request: Request, link: str = ""):
        found = found_or_none(link)
        if not found:
            return JSONResponse({"ok": False}, status_code=410)
        c, pending, ctx = found
        try:
            body = await request.json()
            kind = str(body.get("kind", ""))
            if kind == "login":
                domain = clean_domain(str(body.get("site", "")))
                username, password = str(body.get("username", "")).strip(), str(body.get("password", ""))
                if not domain:
                    raise ValueError("That doesn't look like a website. Try something like amazon.in.")
                if not username or not password or len(username) > MAX_LEN or len(password) > MAX_LEN:
                    raise ValueError("Fill in the username and password.")
                save_credential(ctx, LOGIN + domain, {"username": username, "password": password})
                change = f"login for {domain}"
            elif kind == "info":
                label, value = str(body.get("label", "")).strip()[:80], str(body.get("value", "")).strip()
                if not info_key(label) or not value or len(value) > MAX_LEN * 4:
                    raise ValueError("Fill in what it is and the detail.")
                save_credential(ctx, INFO + info_key(label), {"label": label, "value": value})
                change = f"detail '{label}'"
            else:
                raise ValueError("Unknown item.")
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        except Exception:
            return JSONResponse({"ok": False, "error": "Couldn't read that."}, status_code=400)
        note_change(c, pending, "saved " + change)
        log.info("%s saved a vault item (%s)", c.id, kind)
        return listing(ctx)

    @router.post("/vault/delete")
    async def delete(request: Request, link: str = ""):
        found = found_or_none(link)
        if not found:
            return JSONResponse({"ok": False}, status_code=410)
        c, pending, ctx = found
        try:
            item = str((await request.json()).get("item", ""))
        except Exception:
            item = ""
        if not item.startswith((LOGIN, INFO)) or not delete_item(ctx, item):
            return JSONResponse({"ok": False, "error": "Already gone."}, status_code=400)
        name = item.split(":", 1)[1]
        note_change(c, pending, f"deleted {'login for ' + name if item.startswith(LOGIN) else 'a detail'}")
        return listing(ctx)

    @router.post("/vault/done")
    async def done(link: str = ""):
        found = check_link(services, link)
        if not found:
            return JSONResponse({"ok": False}, status_code=410)
        c, pending = found
        services.registry.update_settings(c.id, {SETTING: None})
        changes = pending.get("changes") or []
        what = "; ".join(changes) if changes else "no changes"
        services.gateway.continue_after(
            c, f"[Done: I updated my vault ({what}). Carry on with what you were doing; if nothing, just "
               "confirm briefly.]")
        return {"ok": True}

    return router
