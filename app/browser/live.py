"""Live view of a user's own browser, for the steps only a person should do: solving a CAPTCHA, or
signing in to a site themselves (including "Sign in with Google").

The agent calls browser_show_user -> the user gets a one-time link (PUBLIC_BASE_URL/browser/live?link=...)
-> they see the page as it is right now, tap and type on it, and press Done -> the agent picks the
task back up. The bot never solves CAPTCHAs; the person does.

Links are HMAC-signed, per user, expire after LIVE_MINUTES, and stop working once they press Done.
"""
import hmac
import html
import json
import logging
import secrets
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.browser.manager import BrowserError
from app.core.google_auth import _page, _sig

log = logging.getLogger(__name__)

LIVE_MINUTES = 20
SETTING = "browser_link"


def make_link(services, customer_id: str, reason: str) -> str:
    """A link to this user's live browser. Making a new one cancels the previous one."""
    s = services.settings
    nonce, exp = secrets.token_urlsafe(12), int(time.time()) + LIVE_MINUTES * 60
    services.registry.update_settings(customer_id, {SETTING: {"nonce": nonce, "exp": exp, "reason": reason[:200]}})
    token = f"{customer_id}.{nonce}.{exp}.{_sig(s.admin_token, 'live', customer_id, nonce, exp)}"
    base = s.public_base_url if s.public_base_url.startswith("https://") else f"http://localhost:{s.port}"
    return f"{base}/browser/live?link={token}"


def check_link(services, token: str):
    """-> (customer, pending dict) if the link is genuine, current and not finished, else None."""
    try:
        cid, nonce, exp, sig = token.split(".")
        exp = int(exp)
    except (ValueError, AttributeError):
        return None
    if not hmac.compare_digest(sig, _sig(services.settings.admin_token, "live", cid, nonce, exp)) or exp < time.time():
        return None
    c = services.registry.get(cid)
    pending = (c.settings.get(SETTING) or {}) if c else {}
    if not c or c.status != "active" or not hmac.compare_digest(pending.get("nonce", ""), nonce):
        return None
    return c, pending


LIVE_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Your assistant's browser</title><style>
:root {{ --bg:#f0f2f5; --card:#fff; --text:#111b21; --muted:#667781; --accent:#00a884; --line:#d1d7db; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0b141a; --card:#1f2c34; --text:#e9edef; --muted:#8696a0; --line:#2a3942; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font:15px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
header {{ padding:10px 12px; background:var(--card); border-bottom:1px solid var(--line); position:sticky; top:0; z-index:2; }}
header b {{ display:block; }} .muted {{ color:var(--muted); font-size:13px; }}
#url {{ font-size:12px; color:var(--muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
#view {{ position:relative; background:#000; }}
#shot {{ width:100%; display:block; cursor:pointer; touch-action:manipulation; }}
#msg {{ position:absolute; inset:0; display:flex; align-items:center; justify-content:center; color:#fff; padding:20px; text-align:center; }}
.bar {{ display:flex; gap:6px; padding:8px 12px; background:var(--card); border-top:1px solid var(--line); flex-wrap:wrap; }}
.bar input {{ flex:1 1 160px; min-width:0; padding:10px; border:1px solid var(--line); border-radius:8px; background:var(--bg); color:var(--text); font-size:16px; }}
button {{ padding:10px 12px; border:1px solid var(--line); border-radius:8px; background:var(--bg); color:var(--text); font-size:14px; cursor:pointer; }}
#done {{ width:100%; border:0; border-radius:24px; background:var(--accent); color:#fff; font-size:16px; font-weight:600; padding:13px; }}
</style></head><body>
<header><b>{title}</b><span class="muted">{reason}</span><div id="url"></div></header>
<div id="view"><img id="shot" alt="The page in your assistant's browser"><div id="msg">Loading…</div></div>
<div class="bar"><input id="txt" placeholder="Type here, then Send" autocomplete="off" autocapitalize="off">
<button data-send>Send</button><button data-key="Enter">Enter</button><button data-key="Backspace">⌫</button>
<button data-key="Tab">Tab</button></div>
<div class="bar"><button data-scroll="-600">▲ Up</button><button data-scroll="600">▼ Down</button>
<button data-back>← Back</button></div>
<div class="bar"><button id="done">Done, carry on</button></div>
<div class="bar muted">Tap on the picture to click. Only you can do the human check; your assistant waits until you
press Done. This link works for {minutes} minutes.</div>
<script>
const link = {link_json};
const img = document.getElementById('shot'), msg = document.getElementById('msg');
let busy = false, stopped = false;
async function refresh() {{
  if (stopped) return;
  try {{
    const r = await fetch('/browser/live/frame?link=' + encodeURIComponent(link) + '&t=' + Date.now());
    if (r.status === 410) {{ stop('This link has finished or expired. Go back to WhatsApp.'); return; }}
    if (!r.ok) {{ msg.textContent = 'The page isn\\'t open any more. Go back to WhatsApp.'; msg.style.display = 'flex'; }}
    else {{
      document.getElementById('url').textContent = r.headers.get('x-page-url') || '';
      const blob = await r.blob(); const old = img.src; img.src = URL.createObjectURL(blob);
      if (old) URL.revokeObjectURL(old); msg.style.display = 'none';
    }}
  }} catch (e) {{}}
  setTimeout(refresh, busy ? 300 : 900);
}}
function stop(text) {{ stopped = true; msg.textContent = text; msg.style.display = 'flex'; }}
async function act(body) {{
  busy = true;
  try {{
    const r = await fetch('/browser/live/act?link=' + encodeURIComponent(link), {{method: 'POST',
      headers: {{'content-type': 'application/json'}}, body: JSON.stringify(body)}});
    if (r.status === 410) stop('This link has finished or expired. Go back to WhatsApp.');
  }} finally {{ busy = false; }}
}}
img.addEventListener('click', e => {{
  const box = img.getBoundingClientRect();
  act({{kind: 'click', x: (e.clientX - box.left) * img.naturalWidth / box.width,
        y: (e.clientY - box.top) * img.naturalHeight / box.height}});
}});
document.querySelector('[data-send]').onclick = () => {{
  const t = document.getElementById('txt'); if (t.value) {{ act({{kind: 'type', text: t.value}}); t.value = ''; }}
}};
document.getElementById('txt').addEventListener('keydown', e => {{
  if (e.key === 'Enter') {{ e.preventDefault(); document.querySelector('[data-send]').click(); }}
}});
document.querySelectorAll('[data-key]').forEach(b => b.onclick = () => act({{kind: 'key', key: b.dataset.key}}));
document.querySelectorAll('[data-scroll]').forEach(b => b.onclick = () => act({{kind: 'scroll', dy: +b.dataset.scroll}}));
document.querySelector('[data-back]').onclick = () => act({{kind: 'back'}});
document.getElementById('done').onclick = async () => {{
  await fetch('/browser/live/done?link=' + encodeURIComponent(link), {{method: 'POST'}});
  stop('✅ Thanks! Your assistant is carrying on. You can close this and go back to WhatsApp.');
  document.querySelectorAll('button, input').forEach(x => x.disabled = true);
}};
refresh();
</script></body></html>"""


def _gone() -> HTMLResponse:
    return _page("<h1>This link has finished</h1><p class='muted'>Live browser links work for "
                 f"{LIVE_MINUTES} minutes, until you press Done. Ask your assistant on WhatsApp if you need a new one.</p>",
                 410)


def build_router(services) -> APIRouter:
    router = APIRouter()

    def found_or_none(link: str):
        found = check_link(services, link)
        if not found or services.browser is None:
            return None
        c, pending = found
        ctx = services.context(c)
        services.browser.hold(ctx, max(0, pending["exp"] - time.time()))
        return c, pending, ctx

    @router.get("/browser/live", response_class=HTMLResponse)
    async def live(link: str = ""):
        found = found_or_none(link)
        if not found:
            return _gone()
        c, pending, _ = found
        return HTMLResponse(LIVE_PAGE.format(
            title=f"{html.escape(c.name)}'s assistant browser", reason=html.escape(pending.get("reason") or ""),
            minutes=LIVE_MINUTES, link_json=json.dumps(link)),
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    @router.get("/browser/live/frame")
    async def frame(link: str = ""):
        found = found_or_none(link)
        if not found:
            return Response(status_code=410)
        try:
            data, url = await services.browser.frame(found[2])
        except BrowserError:
            return Response(status_code=404)
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "no-store", "X-Page-Url": url.encode("ascii", "ignore").decode()[:300]})

    @router.post("/browser/live/act")
    async def act(request: Request, link: str = ""):
        found = found_or_none(link)
        if not found:
            return JSONResponse({"ok": False}, status_code=410)
        try:
            body = await request.json()
            url = await services.browser.live_input(
                found[2], str(body.get("kind", "")), x=float(body.get("x") or 0), y=float(body.get("y") or 0),
                text=str(body.get("text") or ""), key=str(body.get("key") or ""), dy=float(body.get("dy") or 0))
        except (BrowserError, ValueError, TypeError) as e:
            return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=400)
        return {"ok": True, "url": url}

    @router.post("/browser/live/done")
    async def done(link: str = ""):
        found = check_link(services, link)
        if not found:
            return JSONResponse({"ok": False}, status_code=410)
        c, pending = found
        services.registry.update_settings(c.id, {SETTING: None})
        log.info("%s finished a step in the live browser", c.id)
        services.gateway.continue_after(
            c, f"[Done: I finished it myself in the live browser ({pending.get('reason') or 'your request'}). "
               "Read the page and carry on.]")
        return {"ok": True}

    return router
