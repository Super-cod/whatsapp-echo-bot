"""/inbox: a WhatsApp Web-style, read-only view of every user's conversation with the agent.

Localhost-only and ADMIN_TOKEN protected, like /chat and /admin. Updates live by polling.
"""
import json
import mimetypes

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from app.core.security import check_admin_token, is_local_request


def build_router(services) -> APIRouter:
    router = APIRouter()

    def guard(request: Request):
        token = request.query_params.get("token") or request.headers.get("x-admin-token")
        client = request.client.host if request.client else None
        if not (is_local_request(client, request.headers) and check_admin_token(services.settings.admin_token, token)):
            raise HTTPException(403, "Local admin access only (open /inbox?token=ADMIN_TOKEN on this PC)")

    def customer_for(phone: str):
        c = services.registry.by_phone(phone, active_only=False)
        if not c:
            raise HTTPException(404, "Unknown user")
        return c

    @router.get("/inbox", response_class=HTMLResponse)
    async def page(request: Request):
        guard(request)
        return INBOX_HTML

    @router.get("/inbox/api/chats")
    async def chats(request: Request):
        guard(request)
        out = []
        for c in services.registry.list_customers(active_only=False):
            db = services.store.get_db(c.id)
            last = db.one("SELECT id, role, content, created_at FROM messages WHERE role IN ('user','assistant') "
                          "ORDER BY id DESC LIMIT 1")
            count = db.one("SELECT COUNT(*) FROM messages WHERE role IN ('user','assistant')")[0]
            out.append({"phone": c.phone_e164, "name": c.name, "status": c.status,
                        "city": (c.settings.get("profile") or {}).get("city"),
                        "last_id": last["id"] if last else 0, "last_role": last["role"] if last else None,
                        "last_text": (last["content"][:120] if last else ""),
                        "last_at": last["created_at"] if last else c.created_at, "count": count})
        out.sort(key=lambda x: x["last_at"] or "", reverse=True)
        signups = [dict(r) for r in services.registry.db.execute(
            "SELECT phone_e164 AS phone, step, started_at FROM signups ORDER BY started_at DESC")]
        return {"chats": out, "signups": signups}

    @router.get("/inbox/api/messages")
    async def messages(request: Request, phone: str, after_id: int = 0, limit: int = 300):
        guard(request)
        c = customer_for(phone)
        rows = services.store.get_db(c.id).all(
            "SELECT id, role, content, media_json, reaction, created_at FROM messages "
            "WHERE role IN ('user','assistant') AND id > ? ORDER BY id DESC LIMIT ?",
            (after_id, max(1, min(limit, 2000))))
        out = []
        for r in reversed(rows):
            files = []
            for m in json.loads(r["media_json"] or "[]"):
                if m.get("path"):
                    files.append({"path": m["path"], "type": m.get("type"), "size": m.get("size"),
                                  "name": m["path"].rsplit("/", 1)[-1]})
            out.append({"id": r["id"], "role": r["role"], "text": r["content"], "at": r["created_at"], "files": files,
                        "reaction": r["reaction"]})
        return {"name": c.name, "phone": c.phone_e164, "status": c.status,
                "profile": c.settings.get("profile"), "messages": out}

    @router.get("/inbox/api/file")
    async def file(request: Request, phone: str, path: str):
        guard(request)
        ctx = services.context(customer_for(phone))
        try:
            target = ctx.safe_path(path)  # only inside this user's own folder
        except PermissionError:
            raise HTTPException(403, "Not this user's file")
        if not target.is_file():
            raise HTTPException(404, "File not found")
        return FileResponse(target, media_type=mimetypes.guess_type(target.name)[0] or "application/octet-stream",
                            filename=target.name, content_disposition_type="inline")

    return router


INBOX_HTML = r"""<!doctype html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Inbox</title>
<style>
  :root { --bg:#efeae2; --side:#fff; --line:#e9edef; --me:#d9fdd3; --them:#fff; --ink:#111b21; --muted:#667781; --accent:#008069; --hover:#f5f6f6; --sel:#f0f2f5; }
  * { box-sizing:border-box; }
  body { margin:0; font:14.5px/1.4 system-ui, -apple-system, "Segoe UI", sans-serif; color:var(--ink); background:#dadbd3; height:100vh; }
  .app { display:flex; height:100vh; max-width:1600px; margin:0 auto; background:var(--side); box-shadow:0 1px 3px rgba(0,0,0,.15); }
  .side { width:min(380px, 40%); min-width:260px; border-right:1px solid var(--line); display:flex; flex-direction:column; }
  .side header { background:var(--sel); padding:14px 16px; display:flex; justify-content:space-between; align-items:center; }
  .side header b { font-size:16px; }
  .side header span { color:var(--muted); font-size:12px; }
  .search { padding:8px 12px; border-bottom:1px solid var(--line); }
  .search input { width:100%; padding:8px 12px; border-radius:8px; border:0; background:var(--sel); font-size:14px; }
  .list { overflow-y:auto; flex:1; }
  .item { display:flex; gap:12px; padding:10px 14px; cursor:pointer; border-bottom:1px solid var(--line); align-items:center; }
  .item:hover { background:var(--hover); } .item.sel { background:var(--sel); }
  .avatar { width:44px; height:44px; border-radius:50%; background:#dfe5e7; color:#54656f; display:grid; place-items:center; font-weight:600; flex:none; }
  .meta { flex:1; min-width:0; }
  .row { display:flex; justify-content:space-between; gap:8px; }
  .name { font-weight:600; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .time { color:var(--muted); font-size:12px; flex:none; }
  .preview { color:var(--muted); font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .tag { font-size:11px; padding:1px 6px; border-radius:8px; background:#ffe1e1; color:#a00; margin-left:6px; }
  .tag.new { background:#d9fdd3; color:#075e54; }
  .signups { padding:8px 14px; font-size:12px; color:var(--muted); border-top:1px solid var(--line); }
  .main { flex:1; display:flex; flex-direction:column; background:var(--bg); min-width:0; }
  .main header { background:var(--sel); padding:10px 16px; display:flex; gap:12px; align-items:center; border-left:1px solid var(--line); min-height:60px; }
  .main header .sub { color:var(--muted); font-size:12.5px; }
  #log { flex:1; overflow-y:auto; padding:16px 7%; display:flex; flex-direction:column; gap:3px; }
  .day { align-self:center; background:#fff; color:var(--muted); font-size:12px; padding:4px 10px; border-radius:7px; margin:10px 0 6px; box-shadow:0 1px 0.5px rgba(0,0,0,.1); }
  .msg { max-width:min(70%, 620px); padding:6px 9px 4px; border-radius:8px; white-space:pre-wrap; word-wrap:break-word; box-shadow:0 1px 0.5px rgba(0,0,0,.13); }
  .me { align-self:flex-end; background:var(--me); } .them { align-self:flex-start; background:var(--them); }
  .msg { position:relative; } .msg.reacted { margin-bottom:14px; }
  .msg .react { position:absolute; bottom:-13px; right:6px; background:#fff; border-radius:10px; padding:0 4px; font-size:13px; box-shadow:0 1px 2px rgba(0,0,0,.2); }
  .msg .t { font-size:11px; color:var(--muted); float:right; margin:6px 0 -2px 10px; }
  .msg a.file { display:block; margin-top:4px; color:var(--accent); text-decoration:none; font-weight:500; }
  .msg img { display:block; max-width:280px; max-height:280px; border-radius:6px; margin-top:4px; }
  .quote { border-left:3px solid var(--accent); background:rgba(0,0,0,.05); padding:3px 7px; margin-bottom:4px; font-size:13px; color:var(--muted); border-radius:4px; }
  .empty { margin:auto; color:var(--muted); text-align:center; }
  .note { background:#fff8c5; color:#5c4c00; font-size:12px; text-align:center; padding:6px; }
  @media (max-width: 700px) { .side { width:100%; } .main { display:none; } .app.open .side { display:none; } .app.open .main { display:flex; } }
</style></head><body>
<div class="app" id="app">
  <aside class="side">
    <header><b>Inbox</b><span id="count"></span></header>
    <div class="search"><input id="q" placeholder="Search name or number"></div>
    <div class="list" id="list"></div>
    <div class="signups" id="signups"></div>
  </aside>
  <section class="main">
    <header id="head"><div class="sub">Select a chat</div></header>
    <div class="note">View only: nothing here sends WhatsApp messages.</div>
    <div id="log"><div class="empty">Pick a conversation on the left.<br>New messages appear here live.</div></div>
  </section>
</div>
<script>
const token = new URLSearchParams(location.search).get('token') || '';
const q = s => s + (s.includes('?') ? '&' : '?') + 'token=' + encodeURIComponent(token);
let chats = [], current = null, lastId = 0, lastDay = '', seenLast = JSON.parse(localStorage.getItem('inboxSeen') || '{}');
const $ = id => document.getElementById(id);
const fmtTime = iso => new Date(iso).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
const fmtDay = iso => { const d = new Date(iso), t = new Date(); const y = new Date(t); y.setDate(t.getDate() - 1);
  if (d.toDateString() === t.toDateString()) return 'Today'; if (d.toDateString() === y.toDateString()) return 'Yesterday';
  return d.toLocaleDateString([], {day: 'numeric', month: 'long', year: 'numeric'}); };
const listTime = iso => { const d = new Date(iso); return d.toDateString() === new Date().toDateString() ? fmtTime(iso) : d.toLocaleDateString([], {day: 'numeric', month: 'short'}); };
const initials = n => (n || '?').split(/\s+/).map(w => w[0]).join('').slice(0, 2).toUpperCase();

async function loadChats() {
  const r = await fetch(q('/inbox/api/chats'));
  if (!r.ok) { $('list').innerHTML = '<div class="signups">Not authorised: open /inbox?token=ADMIN_TOKEN on this PC.</div>'; return; }
  const data = await r.json(); chats = data.chats;
  $('count').textContent = chats.length + ' chats';
  $('signups').textContent = data.signups.length ? `Signing up now: ${data.signups.map(s => s.phone).join(', ')}` : '';
  renderList();
}
function renderList() {
  const term = $('q').value.toLowerCase();
  $('list').innerHTML = '';
  for (const c of chats.filter(c => !term || c.name.toLowerCase().includes(term) || c.phone.includes(term))) {
    const el = document.createElement('div'); el.className = 'item' + (current === c.phone ? ' sel' : '');
    const unread = c.last_id > (seenLast[c.phone] || 0) && current !== c.phone && c.last_role === 'user';
    el.innerHTML = `<div class="avatar"></div><div class="meta"><div class="row"><span class="name"></span><span class="time"></span></div>
      <div class="row"><span class="preview"></span></div></div>`;
    el.querySelector('.avatar').textContent = initials(c.name);
    el.querySelector('.name').textContent = c.name;
    if (c.status !== 'active') el.querySelector('.name').insertAdjacentHTML('beforeend', '<span class="tag">blocked</span>');
    if (unread) el.querySelector('.name').insertAdjacentHTML('beforeend', '<span class="tag new">new</span>');
    el.querySelector('.time').textContent = c.last_at ? listTime(c.last_at) : '';
    el.querySelector('.preview').textContent = (c.last_role === 'assistant' ? 'Bot: ' : '') + (c.last_text || c.phone);
    el.onclick = () => openChat(c.phone);
    $('list').appendChild(el);
  }
}
function bubble(m) {
  const day = fmtDay(m.at);
  if (day !== lastDay) { const d = document.createElement('div'); d.className = 'day'; d.textContent = day; $('log').appendChild(d); lastDay = day; }
  const b = document.createElement('div'); b.className = 'msg ' + (m.role === 'assistant' ? 'me' : 'them');
  let text = m.text; const rq = text.match(/^\[Replying to: "(.*?)"\] ([\s\S]*)$/);
  if (rq) { const qd = document.createElement('div'); qd.className = 'quote'; qd.textContent = rq[1]; b.appendChild(qd); text = rq[2]; }
  b.appendChild(document.createTextNode(text));
  for (const f of m.files || []) {
    const url = q(`/inbox/api/file?phone=${encodeURIComponent(current)}&path=${encodeURIComponent(f.path)}`);
    if (f.type === 'image') { const i = document.createElement('img'); i.src = url; i.loading = 'lazy'; b.appendChild(i); }
    else { const a = document.createElement('a'); a.className = 'file'; a.href = url; a.target = '_blank'; a.textContent = '📎 ' + f.name; b.appendChild(a); }
  }
  const t = document.createElement('span'); t.className = 't'; t.textContent = fmtTime(m.at); b.appendChild(t);
  if (m.reaction) { const r = document.createElement('span'); r.className = 'react'; r.textContent = m.reaction; b.appendChild(r); b.classList.add('reacted'); }
  $('log').appendChild(b);
}
async function openChat(phone) {
  current = phone; lastId = 0; lastDay = '';
  $('app').classList.add('open'); $('log').innerHTML = '';
  await pollMessages(true); renderList();
}
async function pollMessages(first) {
  if (!current) return;
  const r = await fetch(q(`/inbox/api/messages?phone=${encodeURIComponent(current)}&after_id=${lastId}`));
  if (!r.ok) return;
  const data = await r.json();
  if (first) {
    const p = data.profile || {};
    $('head').innerHTML = `<div class="avatar"></div><div><div class="name"></div><div class="sub"></div></div>`;
    $('head').querySelector('.avatar').textContent = initials(data.name);
    $('head').querySelector('.name').textContent = data.name;
    $('head').querySelector('.sub').textContent = [data.phone, p.city, p.about].filter(Boolean).join(' · ');
    if (!data.messages.length) $('log').innerHTML = '<div class="empty">No messages yet.</div>';
  }
  const nearBottom = $('log').scrollHeight - $('log').scrollTop - $('log').clientHeight < 120;
  for (const m of data.messages) { bubble(m); lastId = m.id; }
  if (data.messages.length && (first || nearBottom)) $('log').scrollTop = $('log').scrollHeight;
  if (lastId) { seenLast[current] = lastId; localStorage.setItem('inboxSeen', JSON.stringify(seenLast)); }
}
$('q').oninput = renderList;
loadChats();
setInterval(() => { loadChats(); pollMessages(false); }, 3000);
</script></body></html>"""
