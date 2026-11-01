"""Public pages: the home page with a "Start on WhatsApp" button, plus the privacy policy and terms
Google's consent screen needs.

The button opens WhatsApp with "Hi" typed to the bot. Because they send the first message, WhatsApp's
24-hour rule doesn't get in the way, and the sign-up chat (app/core/onboarding.py) creates their profile.
"""
import html
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title}</title><style>
:root {{ --bg:#f0f2f5; --card:#fff; --text:#111b21; --muted:#667781; --accent:#00a884; --line:#e9edef; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#0b141a; --card:#1f2c34; --text:#e9edef; --muted:#8696a0;
  --line:#2a3942; }} }}
body {{ margin:0; background:var(--bg); color:var(--text); font:16px/1.6 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }}
main {{ max-width:720px; margin:0 auto; padding:32px 16px; }}
.card {{ background:var(--card); border-radius:14px; padding:24px; box-shadow:0 1px 3px rgba(0,0,0,.08); }}
h1 {{ font-size:26px; margin-top:0; }} h2 {{ font-size:18px; margin-top:24px; }} a {{ color:var(--accent); }}
.muted {{ color:var(--muted); font-size:14px; }} footer {{ margin-top:18px; text-align:center; }}
{extra_css}
</style></head><body><main><div class="card">{body}</div>
<footer class="muted"><a href="/">Home</a> · <a href="/privacy">Privacy</a> · <a href="/terms">Terms</a></footer>
</main></body></html>"""

HOME_CSS = """
.points { list-style:none; padding:0; margin:20px 0; display:grid; gap:14px; }
.points li { display:flex; gap:12px; align-items:flex-start; }
.points .icon { font-size:22px; line-height:1.3; }
.points b { display:block; }
.check { display:flex; gap:10px; align-items:flex-start; font-size:14px; margin:20px 0 16px; cursor:pointer; }
.check input { margin-top:4px; width:18px; height:18px; accent-color:var(--accent); flex:none; }
.start { display:block; text-align:center; font-weight:600; text-decoration:none; border-radius:10px;
  padding:13px 18px; background:var(--accent); color:#fff; }
.start[aria-disabled=true] { opacity:.45; pointer-events:none; }
"""

HOME_JS = """
const box = document.getElementById('consent'), start = document.getElementById('start');
const sync = () => start.setAttribute('aria-disabled', box.checked ? 'false' : 'true');
box.addEventListener('change', sync); sync();
"""


def build_router(services) -> APIRouter:
    router = APIRouter()
    s = services.settings
    name = html.escape(s.app_name)
    contact = (f'<a href="mailto:{html.escape(s.contact_email)}">{html.escape(s.contact_email)}</a>'
               if s.contact_email else "a WhatsApp message to the assistant")

    def page(title, body, extra_css=""):
        return HTMLResponse(PAGE.format(title=f"{title} · {name}", body=body, extra_css=extra_css))

    @router.get("/", response_class=HTMLResponse)
    async def home():
        wa = services.channels.get("whatsapp")
        number = await wa.own_number() if wa and hasattr(wa, "own_number") else None
        if number:
            start = f"""<label class="check"><input type="checkbox" id="consent">
  <span>I agree to the <a href="/privacy">privacy policy</a> and <a href="/terms">terms</a>.</span></label>
<a class="start" id="start" href="https://wa.me/{number}?text={quote('Hi')}" rel="noopener">Start on WhatsApp</a>
<p class="muted">WhatsApp opens with "Hi" ready to send. The assistant asks your name and sets up your profile.</p>
<script>{HOME_JS}</script>"""
        else:
            start = '<p class="muted">The WhatsApp link isn\'t available right now. Please try again later.</p>'
        return page("Home", f"""<h1>{name}</h1>
<p>A private AI assistant on WhatsApp: reminders, research, email, notes and more.</p>
<ul class="points">
  <li><span class="icon">🔒</span><span><b>Your accounts stay locked</b>
    <span class="muted">Connected accounts (like Google) are stored encrypted, and only your own assistant can use them.</span></span></li>
  <li><span class="icon">🗂️</span><span><b>Your own private space</b>
    <span class="muted">Your chats, files and notes are kept separate from every other user's. We never sell your data.</span></span></li>
  <li><span class="icon">✋</span><span><b>Nothing happens without your OK</b>
    <span class="muted">Emails, forms and anything with consequences only go out after you say yes.</span></span></li>
</ul>
{start}
<p class="muted">Contact: {contact}</p>""", HOME_CSS)

    @router.get("/privacy", response_class=HTMLResponse)
    async def privacy():
        return page("Privacy policy", f"""<h1>Privacy policy</h1>
<p class="muted">{name}</p>
<h2>What we store</h2>
<p>Your WhatsApp number, the name and details you give when you sign up, your messages with the assistant,
files you send it, and notes, reminders and facts it saves for you. It's stored on the operator's own computer,
in a database that belongs to you alone.</p>
<h2>Google account data</h2>
<p>Connecting Google is optional and you choose what to share (Gmail, Calendar, Tasks, Drive). The assistant uses
that access only to do what you ask in your chat, for example finding an email, adding an event or reading a file.
Your Google tokens are stored encrypted, and only your assistant can use them.</p>
<p>Emails are sent and calendar invitations go out only after you explicitly say yes.</p>
<p>{name}'s use and transfer of information received from Google APIs will adhere to the
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services User Data Policy</a>,
including the Limited Use requirements. Google data is not sold, not used for advertising, not used to train
general AI models and not shared with anyone, except as needed to answer your requests.</p>
<h2>AI processing</h2>
<p>To answer you, the parts of your conversation (and of any Google data) needed for the request you made are sent
to the AI model provider that powers the assistant. Nothing else is shared.</p>
<h2>Your choices</h2>
<p>Say "disconnect Google" in the chat to revoke access and delete the stored tokens immediately, or remove
access at <a href="https://myaccount.google.com/permissions">myaccount.google.com/permissions</a>. To delete
your data entirely, message the assistant or contact {contact}.</p>""")

    @router.get("/terms", response_class=HTMLResponse)
    async def terms():
        return page("Terms", f"""<h1>Terms of use</h1>
<p class="muted">{name}</p>
<p>{name} is a personal assistant provided as-is, without warranty. It can make mistakes, so check important
information (travel, money, deadlines) before relying on it.</p>
<p>Don't use it for anything illegal, or to send spam or harass anyone. Access can be removed for misuse.</p>
<p>Actions with consequences, like sending email, submitting forms or making purchases, are always shown to you
first and only happen when you approve them.</p>
<p>See the <a href="/privacy">privacy policy</a> for how your data is handled. Questions: {contact}.</p>""")

    return router
