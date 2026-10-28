"""Gmail tools. Hidden from the model unless Google OAuth is configured."""
import base64
from email.message import EmailMessage

from app.core.google_auth import GoogleClient, GoogleNotConnected
from app.tools._web import html_to_text
from app.tools.base import Tool

API = "https://gmail.googleapis.com/gmail/v1/users/me"


def _raw(to, subject, body, cc=None) -> str:
    m = EmailMessage()
    m["To"], m["Subject"] = to, subject
    if cc:
        m["Cc"] = cc
    m.set_content(body)
    return base64.urlsafe_b64encode(m.as_bytes()).decode()


def _header(msg, name):
    for h in msg.get("payload", {}).get("headers", []):
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


def _body(part) -> str:
    """Prefer text/plain; fall back to text/html converted to text."""
    plain, htm = [], []

    def walk(p):
        data = p.get("body", {}).get("data")
        if data:
            text = base64.urlsafe_b64decode(data + "===").decode("utf-8", "replace")
            if p.get("mimeType") == "text/plain":
                plain.append(text)
            elif p.get("mimeType") == "text/html":
                htm.append(text)
        for c in p.get("parts", []) or []:
            walk(c)
    walk(part)
    if plain:
        return "\n".join(plain)
    return html_to_text("\n".join(htm))[1] if htm else ""


class _Gmail(Tool):
    timeout = 45

    def available(self, settings):
        return settings.google_configured

    async def run(self, ctx, **kw):
        try:
            return await self.call(GoogleClient(ctx), **kw)
        except GoogleNotConnected as e:
            return f"Error: {e}"


class GmailSearch(_Gmail):
    name = "gmail_search"
    description = "Search the user's Gmail (Gmail search syntax, e.g. 'from:bank newer_than:7d'). Returns id, from, subject, date, snippet."
    parameters = {"type": "object", "properties": {"query": {"type": "string"}, "max_results": {"type": "integer", "default": 10}},
                  "required": ["query"]}
    risk = "read"
    external = True

    async def call(self, g, query, max_results=10):
        res = await g.request("GET", f"{API}/messages", params={"q": query, "maxResults": min(int(max_results), 25)})
        out = []
        for m in res.get("messages", []):
            full = await g.request("GET", f"{API}/messages/{m['id']}", params={
                "format": "metadata", "metadataHeaders": ["From", "Subject", "Date"]})
            out.append(f"id={m['id']} | {_header(full, 'Date')} | From: {_header(full, 'From')} | "
                       f"Subject: {_header(full, 'Subject')}\n  {full.get('snippet', '')}")
        return "\n".join(out) or "No emails found."


class GmailRead(_Gmail):
    name = "gmail_read"
    description = "Read one email by id (from gmail_search)."
    parameters = {"type": "object", "properties": {"message_id": {"type": "string"}}, "required": ["message_id"]}
    risk = "read"
    external = True

    async def call(self, g, message_id):
        m = await g.request("GET", f"{API}/messages/{message_id}", params={"format": "full"})
        return (f"From: {_header(m, 'From')}\nTo: {_header(m, 'To')}\nDate: {_header(m, 'Date')}\n"
                f"Subject: {_header(m, 'Subject')}\n\n{_body(m.get('payload', {}))[:10000]}")


class GmailDraft(_Gmail):
    name = "gmail_draft"
    description = "Create a draft email (not sent)."
    parameters = {"type": "object", "properties": {"to": {"type": "string"}, "subject": {"type": "string"},
                                                   "body": {"type": "string"}, "cc": {"type": "string"}},
                  "required": ["to", "subject", "body"]}
    risk = "low"

    async def call(self, g, to, subject, body, cc=None):
        d = await g.request("POST", f"{API}/drafts", json={"message": {"raw": _raw(to, subject, body, cc)}})
        return f"Draft created (id {d.get('id')}) to {to}: {subject}"

    def notice(self, args):
        return f"Draft saved to {args.get('to')}: {args.get('subject')}"


class GmailSend(_Gmail):
    name = "gmail_send"
    description = "Send an email from the user's Gmail. The user is asked to approve it first."
    parameters = GmailDraft.parameters
    risk = "high"

    async def call(self, g, to, subject, body, cc=None):
        m = await g.request("POST", f"{API}/messages/send", json={"raw": _raw(to, subject, body, cc)})
        return f"Email sent (id {m.get('id')}) to {to}: {subject}"

    def preview(self, args):
        cc = f"\nCc: {args['cc']}" if args.get("cc") else ""
        body = args.get("body", "")
        return (f"📧 Send email\nTo: {args.get('to')}{cc}\nSubject: {args.get('subject')}\n\n"
                f"{body[:600]}{'…' if len(body) > 600 else ''}")
