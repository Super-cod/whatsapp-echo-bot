"""Local test channel: a web chat at /chat (and a websocket the CLI also uses).

Lets you talk to the agent as any registered customer without WhatsApp.
Localhost-only and protected by ADMIN_TOKEN.
"""
import base64
import json
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, PlainTextResponse
from zoneinfo import ZoneInfo

from app.channels.base import Channel, IncomingMessage
from app.core.security import check_admin_token, is_local_request
from app.util import normalize_phone, parse_iso

log = logging.getLogger(__name__)


class LocalChannel(Channel):
    name = "local"

    def __init__(self):
        self.sockets: dict[str, set[WebSocket]] = {}
        self.sent: list[dict] = []  # everything sent, handy for tests and the CLI history

    async def _push(self, to: str, event: dict, record: bool = True):
        to = normalize_phone(to)
        event = {"to": to, **event}
        if record:
            self.sent.append(event)
            del self.sent[:-500]
        for ws in list(self.sockets.get(to, ())):
            try:
                await ws.send_text(json.dumps(event))
            except Exception:
                self.sockets[to].discard(ws)

    async def send_text(self, to, text, reply_to=None):
        mid = "local-out-" + uuid.uuid4().hex[:12]
        await self._push(to, {"type": "text", "text": text, "message_id": mid, "reply_to": reply_to})
        return mid

    async def send_buttons(self, to, text, buttons):
        await self._push(to, {"type": "buttons", "text": text,
                              "buttons": [{"id": i, "title": t} for i, t in buttons]})

    async def send_reaction(self, to, message_id, emoji):
        await self._push(to, {"type": "reaction", "message_id": message_id, "emoji": emoji})

    async def mark_read(self, to, message_id, typing=False):
        await self._push(to, {"type": "read", "message_id": message_id, "typing": typing})

    async def send_image(self, to, path: Path, caption=""):
        data = base64.b64encode(Path(path).read_bytes()).decode()
        await self._push(to, {"type": "image", "caption": caption, "data_url": f"data:image/png;base64,{data}"})

    async def send_document(self, to, path: Path, caption="", filename=None):
        import mimetypes
        path = Path(path)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        data = base64.b64encode(path.read_bytes()).decode()
        mid = "local-out-" + uuid.uuid4().hex[:12]
        await self._push(to, {"type": "document", "message_id": mid, "filename": filename or path.name,
                              "caption": caption, "data_url": f"data:{mime};base64,{data}"})
        return mid

    async def show(self, to: str, event: dict):
        """Mirror another channel's chat (WhatsApp) into an open /chat page. Nothing happens if none is open."""
        if self.sockets.get(normalize_phone(to)):
            await self._push(to, {**event, "via": "whatsapp"}, record=False)

    def texts_to(self, to: str) -> list[str]:
        to = normalize_phone(to)
        return [e["text"] for e in self.sent if e["to"] == to and e["type"] in ("text", "buttons")]


def _authorized(settings, client_host, headers, token) -> bool:
    return is_local_request(client_host, headers) and check_admin_token(settings.admin_token, token)


def build_router(services) -> APIRouter:
    router = APIRouter()
    channel: LocalChannel = services.channels["local"]

    def guard(request: Request):
        token = request.query_params.get("token") or request.headers.get("x-admin-token")
        client = request.client.host if request.client else None
        if not _authorized(services.settings, client, request.headers, token):
            raise HTTPException(403, "Local admin access only (set ?token=ADMIN_TOKEN)")

    @router.get("/chat", response_class=HTMLResponse)
    async def chat_page(request: Request):
        guard(request)
        return CHAT_HTML

    @router.get("/chat/api/customers")
    async def customers(request: Request):
        guard(request)
        return [{"id": c.id, "name": c.name, "phone": c.phone_e164} for c in services.registry.list_customers()]

    @router.get("/chat/api/history")
    async def history(request: Request, phone: str):
        guard(request)
        c = services.registry.by_phone(phone)
        if not c:
            raise HTTPException(404, "Unknown customer")
        rows = services.store.get_db(c.id).all(
            "SELECT role, content, channel_message_id FROM messages WHERE role IN ('user','assistant') "
            "ORDER BY id DESC LIMIT 50")
        return [dict(r) for r in reversed(rows)]

    @router.get("/admin/status")
    async def admin_status(request: Request):
        guard(request)
        db = services.registry.db
        return {
            "customers": [{"id": c.id, "name": c.name, "phone": c.phone_e164, "status": c.status,
                           "profile": c.settings.get("profile"),
                           "last_inbound_at": c.last_inbound_at, "last_channel": c.last_channel}
                          for c in services.registry.list_customers(active_only=False)],
            "signups_in_progress": [dict(r) for r in db.execute(
                "SELECT phone_e164, step, started_at FROM signups ORDER BY started_at DESC LIMIT 20")],
            "jobs": {r["status"]: r["n"] for r in db.execute("SELECT status, COUNT(*) n FROM jobs GROUP BY status")},
            "recent_failures": [dict(r) for r in db.execute(
                "SELECT id, customer_id, kind, error, updated_at FROM jobs WHERE status='failed' ORDER BY id DESC LIMIT 10")],
            "unknown_senders": [dict(r) for r in db.execute(
                "SELECT phone, channel, received_at FROM unknown_senders ORDER BY id DESC LIMIT 20")],
        }

    @router.get("/admin/history", response_class=PlainTextResponse)
    async def admin_history(request: Request, phone: str | None = None, limit: int = 500):
        """Full saved conversation with one customer, as a readable transcript."""
        guard(request)
        if not phone:
            return "Add &phone=+91XXXXXXXXXX. Customers:\n" + "\n".join(
                f"  {c.phone_e164}  {c.name}" for c in services.registry.list_customers(active_only=False))
        c = services.registry.by_phone(phone, active_only=False)
        if not c:
            raise HTTPException(404, "Unknown customer")
        tz = ZoneInfo(services.settings.timezone)
        rows = services.store.get_db(c.id).all(
            "SELECT role, content, created_at FROM messages WHERE role IN ('user','assistant') "
            "ORDER BY id DESC LIMIT ?", (max(1, min(limit, 5000)),))
        lines, day = [f"Conversation with {c.name} ({c.phone_e164})"], None
        for r in reversed(rows):
            t = parse_iso(r["created_at"]).astimezone(tz)
            if t.date() != day:
                day = t.date()
                lines.append(f"\n----- {t:%A %d %B %Y} -----")
            who = c.name if r["role"] == "user" else "Agent"
            lines.append(f"[{t:%H:%M}] {who}: {r['content']}")
        return "\n".join(lines)

    @router.websocket("/chat/ws")
    async def ws_endpoint(ws: WebSocket):
        token = ws.query_params.get("token")
        client = ws.client.host if ws.client else None
        if not _authorized(services.settings, client, ws.headers, token):
            await ws.close(code=4403)
            return
        try:
            phone = normalize_phone(ws.query_params.get("phone", ""))
        except ValueError:
            await ws.close(code=4400)
            return
        await ws.accept()
        channel.sockets.setdefault(phone, set()).add(ws)
        try:
            while True:
                data = json.loads(await ws.receive_text())
                mid = "local-" + uuid.uuid4().hex[:12]
                msg = IncomingMessage(channel="local", sender=phone, message_id=mid,
                                      text=data.get("text", "") if data.get("type") == "text" else "",
                                      button_id=data.get("id") if data.get("type") == "button" else None,
                                      reply_to=data.get("reply_to") or None)
                await ws.send_text(json.dumps({"type": "ack", "message_id": mid, "client_id": data.get("client_id")}))
                status = await services.gateway.receive(msg)
                if status == "ignored":
                    await ws.send_text(json.dumps({"type": "system", "text": "This number is not an active customer."}))
        except WebSocketDisconnect:
            pass
        finally:
            channel.sockets.get(phone, set()).discard(ws)

    return router


CHAT_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent – local chat</title>
<style>
  :root { --bg:#efeae2; --me:#d9fdd3; --them:#fff; --ink:#111b21; --muted:#667781; --accent:#008069; }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.4 system-ui, sans-serif; background:var(--bg); color:var(--ink); height:100vh; display:flex; flex-direction:column; }
  header { background:var(--accent); color:#fff; padding:10px 16px; display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
  header select { padding:4px 6px; border-radius:6px; border:0; }
  #log { flex:1; overflow-y:auto; padding:16px; display:flex; flex-direction:column; gap:6px; }
  .msg { max-width:min(75%, 640px); padding:7px 10px; border-radius:8px; white-space:pre-wrap; position:relative; box-shadow:0 1px 0.5px rgba(0,0,0,.13); }
  .me { align-self:flex-end; background:var(--me); }
  .them { align-self:flex-start; background:var(--them); }
  .sys { align-self:center; color:var(--muted); font-size:13px; }
  .react { position:absolute; bottom:-12px; right:4px; background:#fff; border-radius:10px; padding:0 4px; font-size:13px; box-shadow:0 1px 2px rgba(0,0,0,.2); }
  .ticks { font-size:12px; color:var(--muted); margin-left:6px; letter-spacing:-3px; float:right; margin-top:4px; }
  .ticks.read { color:#53bdeb; }
  .typing { align-self:flex-start; background:var(--them); padding:10px 12px; border-radius:8px; display:flex; gap:4px; box-shadow:0 1px 0.5px rgba(0,0,0,.13); }
  .typing i { width:7px; height:7px; border-radius:50%; background:#8696a0; animation:blink 1.4s infinite both; }
  .typing i:nth-child(2) { animation-delay:.2s; } .typing i:nth-child(3) { animation-delay:.4s; }
  @keyframes blink { 0%, 80%, 100% { opacity:.25; transform:translateY(0); } 40% { opacity:1; transform:translateY(-3px); } }
  .btns { display:flex; gap:6px; margin-top:6px; }
  .btns button { flex:1; border:1px solid #d1d7db; background:#fff; color:var(--accent); border-radius:6px; padding:6px; cursor:pointer; font-weight:600; }
  .btns button:disabled { opacity:.5; cursor:default; }
  img.shot { max-width:100%; border-radius:6px; margin-top:4px; }
  form { display:flex; gap:8px; padding:10px; background:#f0f2f5; }
  .msg[data-mid] { cursor:pointer; }
  .quote { border-left:3px solid var(--accent); background:rgba(0,0,0,.05); padding:3px 7px; margin-bottom:4px; font-size:13px; color:var(--muted); border-radius:4px; white-space:pre-wrap; max-height:3.2em; overflow:hidden; }
  #replybar { background:#f0f2f5; padding:6px 12px 0; font-size:13px; color:var(--muted); display:flex; gap:8px; align-items:center; }
  #replybar .quote { flex:1; margin:0; }
  #replybar button { border:0; background:none; font-size:18px; cursor:pointer; color:var(--muted); }
  input[type=text] { flex:1; padding:10px 12px; border-radius:8px; border:0; font-size:15px; }
  form button { background:var(--accent); color:#fff; border:0; border-radius:8px; padding:0 16px; font-weight:600; cursor:pointer; }
</style></head><body>
<header><strong>Local chat</strong> <label>as <select id="who"></select></label> <span id="status">connecting…</span></header>
<div id="log"></div>
<div id="replybar" hidden><div class="quote" id="replytext"></div><button type="button" id="replyx" title="Cancel reply">×</button></div>
<form id="f"><input id="t" type="text" autocomplete="off" placeholder="Type a message (tap a message to reply to it)"><button>Send</button></form>
<script>
const token = new URLSearchParams(location.search).get('token') || '';
const log = document.getElementById('log'), who = document.getElementById('who'), statusEl = document.getElementById('status');
const bubbles = {}; let ws, pending = {};
let replyTo = null;
function add(cls, text, quoteOf) {
  const d = document.createElement('div'); d.className = 'msg ' + cls; d.dataset.text = text;
  if (quoteOf && quoteOf.dataset.text) { const q = document.createElement('div'); q.className = 'quote'; q.textContent = quoteOf.dataset.text; d.appendChild(q); }
  d.appendChild(document.createTextNode(text)); log.appendChild(d); log.scrollTop = log.scrollHeight; return d;
}
function track(b, mid) { if (!b || !mid) return; bubbles[mid] = b; b.dataset.mid = mid; b.onclick = () => startReply(b); }
function startReply(b) { replyTo = b.dataset.mid; document.getElementById('replytext').textContent = b.dataset.text; document.getElementById('replybar').hidden = false; document.getElementById('t').focus(); }
function cancelReply() { replyTo = null; document.getElementById('replybar').hidden = true; }
let typingEl = null, typingTimer = null;
function ticks(b, read) { if (!b) return; let t = b.querySelector('.ticks'); if (!t) { t = document.createElement('span'); t.className = 'ticks'; b.appendChild(t); } t.textContent = read ? '✓✓' : '✓'; t.classList.toggle('read', read); }
function showTyping() { if (!typingEl) { typingEl = document.createElement('div'); typingEl.className = 'typing'; typingEl.innerHTML = '<i></i><i></i><i></i>'; } log.appendChild(typingEl); log.scrollTop = log.scrollHeight; clearTimeout(typingTimer); typingTimer = setTimeout(hideTyping, 25000); }
function hideTyping() { if (typingEl && typingEl.parentNode) typingEl.remove(); clearTimeout(typingTimer); }
function react(mid, emoji) { const b = bubbles[mid]; if (!b) return; let r = b.querySelector('.react'); if (!r) { r = document.createElement('span'); r.className = 'react'; b.appendChild(r); } r.textContent = emoji; }
async function loadCustomers() {
  const res = await fetch('/chat/api/customers?token=' + encodeURIComponent(token));
  if (!res.ok) { statusEl.textContent = 'not authorised – open /chat?token=ADMIN_TOKEN'; return; }
  const list = await res.json();
  who.innerHTML = list.map(c => `<option value="${c.phone}">${c.name} (${c.phone})</option>`).join('');
  if (!list.length) statusEl.textContent = 'no customers yet – run scripts/add_customer.py'; else connect();
}
let gen = 0, retryTimer = null;
async function connect() {
  const my = ++gen; clearTimeout(retryTimer);
  if (ws) ws.close();
  log.innerHTML = ''; hideTyping();
  const phone = who.value;
  const h = await fetch(`/chat/api/history?token=${encodeURIComponent(token)}&phone=${encodeURIComponent(phone)}`);
  if (h.ok) for (const m of await h.json()) { const b = add(m.role === 'user' ? 'me' : 'them', m.content); if (m.role === 'user') ticks(b, true); track(b, m.channel_message_id); }
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(`${proto}://${location.host}/chat/ws?token=${encodeURIComponent(token)}&phone=${encodeURIComponent(phone)}`);
  ws.onopen = () => statusEl.textContent = 'live';
  ws.onclose = () => {
    if (my !== gen) return;  // we switched chats on purpose
    statusEl.textContent = 'reconnecting…';
    if (document.visibilityState === 'visible') retryTimer = setTimeout(connect, 2000);
  };
  ws.onmessage = ev => {
    const e = JSON.parse(ev.data);
    if (['text', 'buttons', 'image', 'document', 'system'].includes(e.type)) hideTyping();
    if (e.type === 'ack') { if (pending[e.client_id]) { track(pending[e.client_id], e.message_id); ticks(bubbles[e.message_id], false); delete pending[e.client_id]; } }
    else if (e.type === 'read') { ticks(bubbles[e.message_id], true); if (e.typing) showTyping(); }
    else if (e.type === 'text') track(add('them', e.text, e.reply_to && bubbles[e.reply_to]), e.message_id);
    else if (e.type === 'system') add('sys', e.text);
    else if (e.type === 'incoming') { const b = add('me', e.text); ticks(b, false); track(b, e.message_id); }
    else if (e.type === 'reaction') react(e.message_id, e.emoji);
    else if (e.type === 'document') { const b = add('them', e.caption || ''); const a = document.createElement('a'); a.href = e.data_url; a.download = e.filename; a.textContent = '📎 ' + e.filename; a.style.display = 'block'; b.appendChild(a); }
    else if (e.type === 'image') { const b = add('them', e.caption || ''); const i = document.createElement('img'); i.className = 'shot'; i.src = e.data_url; b.appendChild(i); }
    else if (e.type === 'buttons') {
      const b = add('them', e.text); const row = document.createElement('div'); row.className = 'btns';
      for (const btn of e.buttons) { const x = document.createElement('button'); x.textContent = btn.title;
        x.onclick = () => { row.querySelectorAll('button').forEach(y => y.disabled = true); send({type: 'button', id: btn.id}, btn.title); };
        row.appendChild(x); }
      b.appendChild(row);
    }
  };
}
function send(obj, label) {
  const cid = Math.random().toString(36).slice(2); obj.client_id = cid;
  if (replyTo) obj.reply_to = replyTo;
  pending[cid] = add('me', label, replyTo && bubbles[replyTo]); cancelReply(); ws.send(JSON.stringify(obj));
}
document.getElementById('replyx').onclick = cancelReply;
document.getElementById('f').onsubmit = ev => { ev.preventDefault(); const t = document.getElementById('t'); if (!t.value.trim() || !ws || ws.readyState !== 1) return; send({type: 'text', text: t.value}, t.value); t.value = ''; };
who.onchange = connect;
// Live while the page is open; when it's in the background and the connection drops, catch up on return.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && who.value && (!ws || ws.readyState > 1)) connect();
});
loadCustomers();
</script></body></html>"""
