"""WhatsApp Cloud API adapter: webhook verification + signature check, parsing, sending."""
import asyncio
import logging
import mimetypes
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Query, Request, Response

from app.channels.base import Channel, IncomingMessage
from app.config import Settings
from app.core.security import verify_signature
from app.util import parse_iso, utcnow

log = logging.getLogger(__name__)

TEXT_LIMIT = 4096
BUTTON_BODY_LIMIT = 1024
WINDOW = timedelta(hours=24)


def _digits(phone: str) -> str:
    return "".join(ch for ch in phone if ch.isdigit())


def log_statuses(data: dict) -> list[dict]:
    """Delivery reports for messages we sent (sent / delivered / read / failed). Failures are logged
    with WhatsApp's reason (e.g. 'not in allowed list', 'more than 24 hours since the user replied')."""
    out = []
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            for st in change.get("value", {}).get("statuses", []) or []:
                info = {"id": st.get("id"), "status": st.get("status"), "to": st.get("recipient_id"),
                        "errors": [{"code": e.get("code"), "title": e.get("title"),
                                    "details": (e.get("error_data") or {}).get("details") or e.get("message")}
                                   for e in st.get("errors") or []]}
                out.append(info)
                if info["status"] == "failed":
                    log.warning("WhatsApp could NOT deliver %s to %s: %s", info["id"], info["to"],
                                "; ".join(f"{e['code']} {e['title']}: {e['details']}" for e in info["errors"]))
                else:
                    log.info("WhatsApp %s %s to %s", info["status"], info["id"], info["to"])
    return out


def parse_payload(data: dict) -> list[IncomingMessage]:
    out = []
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            for m in change.get("value", {}).get("messages", []) or []:
                kind = m.get("type")
                msg = IncomingMessage(channel="whatsapp", sender=m.get("from", ""), message_id=m.get("id", ""))
                if kind == "text":
                    msg.text = m["text"]["body"]
                elif kind == "interactive":
                    reply = m["interactive"].get("button_reply") or m["interactive"].get("list_reply") or {}
                    msg.button_id, msg.text = reply.get("id"), reply.get("title", "")
                elif kind == "button":  # quick-reply on a template
                    msg.button_id, msg.text = m["button"].get("payload"), m["button"].get("text", "")
                elif kind in ("audio", "voice"):
                    a = m.get(kind, {})
                    msg.media = [{"type": "audio", "id": a.get("id"), "mime": a.get("mime_type", "audio/ogg")}]
                elif kind == "image":
                    im = m["image"]
                    msg.media = [{"type": "image", "id": im.get("id"), "mime": im.get("mime_type", "image/jpeg"),
                                  "caption": im.get("caption", "")}]
                    msg.text = im.get("caption", "")
                elif kind in ("document", "video"):
                    d = m.get(kind, {})
                    msg.media = [{"type": kind, "id": d.get("id"), "mime": d.get("mime_type", "application/octet-stream"),
                                  "filename": d.get("filename") or "", "caption": d.get("caption", "")}]
                    msg.text = d.get("caption", "")
                elif kind == "reaction":  # they reacted to one of our messages
                    r = m.get("reaction") or {}
                    msg.reaction, msg.reply_to = r.get("emoji") or "", r.get("message_id")
                    out.append(msg)
                    continue
                else:
                    msg.text = f"[The user sent a {kind} message, which I can't read yet.]"
                msg.reply_to = (m.get("context") or {}).get("id")  # set when they swipe-replied to a message
                out.append(msg)
    return out


def _data_url(path, mime: str) -> str:
    import base64
    return f"data:{mime};base64,{base64.b64encode(Path(path).read_bytes()).decode()}"


class WhatsAppChannel(Channel):
    name = "whatsapp"
    RETRY_DELAYS = (1, 2, 4, 8)  # for 429 / 5xx / network errors; 5 tries in all

    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.s = settings
        self.base = f"https://graph.facebook.com/{settings.graph_api_version}"
        self.http = http or httpx.AsyncClient(timeout=30)
        self.watchers = []  # e.g. the local /chat page, so an open page shows this chat live

    async def _show(self, to, event: dict):
        for watch in self.watchers:
            try:
                await watch(to, event)
            except Exception as e:
                log.debug("chat watcher failed: %s", e)

    @property
    def _auth(self):
        return {"Authorization": f"Bearer {self.s.whatsapp_token}"}

    async def own_number(self) -> str | None:
        """The bot's own number in digits (for wa.me links), looked up once from Meta."""
        if getattr(self, "_own_number", None) is None and self.s.whatsapp_configured:
            try:
                r = await self.http.get(f"{self.base}/{self.s.whatsapp_phone_number_id}",
                                        params={"fields": "display_phone_number"}, headers=self._auth)
                r.raise_for_status()
                self._own_number = _digits(r.json().get("display_phone_number", "")) or None
            except Exception as e:
                log.warning("Couldn't look up our WhatsApp number: %s", e)
        return getattr(self, "_own_number", None)

    async def _post(self, payload: dict) -> dict | None:
        if not self.s.whatsapp_configured:
            log.warning("WhatsApp not configured; dropping outgoing %s", payload.get("type"))
            return None
        url = f"{self.base}/{self.s.whatsapp_phone_number_id}/messages"
        body = {"messaging_product": "whatsapp", **payload}
        if "to" in payload:
            body["recipient_type"] = "individual"
        for attempt, delay in enumerate((*self.RETRY_DELAYS, None)):
            try:
                r = await self.http.post(url, json=body, headers=self._auth)
            except httpx.HTTPError as e:
                r, problem = None, str(e)
            else:
                if not r.is_error:
                    return r.json()
                problem = f"{r.status_code}: {r.text[:500]}"
                if r.status_code != 429 and r.status_code < 500:
                    delay = None  # a bad request won't get better by retrying
            if delay is None:
                log.error("WhatsApp send failed after %d attempt(s) (%s)", attempt + 1, problem)
                return None
            log.warning("WhatsApp send failed (%s); retrying in %ss", problem[:120], delay)
            await asyncio.sleep(delay)

    async def send_text(self, to, text, reply_to=None):
        text = text or "(empty)"
        sent_id = None
        for i in range(0, len(text), TEXT_LIMIT):
            payload = {"to": _digits(to), "type": "text",
                       "text": {"body": text[i:i + TEXT_LIMIT], "preview_url": False}}
            if reply_to and reply_to.startswith("wamid.") and i == 0:
                payload["context"] = {"message_id": reply_to}  # shows as a quoted reply
            res = await self._post(payload)
            sent_id = sent_id or ((res or {}).get("messages") or [{}])[0].get("id")
        await self._show(to, {"type": "text", "text": text, "message_id": sent_id, "reply_to": reply_to})
        return sent_id

    async def send_buttons(self, to, text, buttons):
        if len(text) > BUTTON_BODY_LIMIT:
            await self.send_text(to, text)
            text = "Please choose:"
        await self._post({"to": _digits(to), "type": "interactive", "interactive": {
            "type": "button", "body": {"text": text},
            "action": {"buttons": [{"type": "reply", "reply": {"id": bid[:256], "title": title[:20]}}
                                   for bid, title in buttons[:3]]}}})
        await self._show(to, {"type": "buttons", "text": text,
                              "buttons": [{"id": bid, "title": title} for bid, title in buttons[:3]]})

    async def send_reaction(self, to, message_id, emoji):
        if not message_id or not message_id.startswith("wamid."):
            return
        await self._post({"to": _digits(to), "type": "reaction",
                          "reaction": {"message_id": message_id, "emoji": emoji}})
        await self._show(to, {"type": "reaction", "message_id": message_id, "emoji": emoji})

    async def mark_read(self, to, message_id, typing=False):
        """Blue ticks, plus WhatsApp's typing indicator. It disappears when we reply,
        or after ~25s, so long tasks call this again to keep it showing."""
        if not message_id or not message_id.startswith("wamid."):
            return
        payload = {"status": "read", "message_id": message_id}
        if typing:
            payload["typing_indicator"] = {"type": "text"}
        await self._post(payload)
        await self._show(to, {"type": "read", "message_id": message_id, "typing": typing})

    async def _upload(self, path: Path, mime: str) -> str | None:
        try:
            r = await self.http.post(
                f"{self.base}/{self.s.whatsapp_phone_number_id}/media", headers=self._auth,
                data={"messaging_product": "whatsapp", "type": mime},
                files={"file": (path.name, path.read_bytes(), mime)})
            r.raise_for_status()
            return r.json()["id"]
        except Exception as e:
            log.error("Media upload failed for %s: %s", path.name, e)
            return None

    async def send_image(self, to, path: Path, caption=""):
        if not self.s.whatsapp_configured:
            return
        media_id = await self._upload(Path(path), "image/png")
        if not media_id:
            await self.send_text(to, f"(Couldn't attach image) {caption}")
            return
        await self._post({"to": _digits(to), "type": "image", "image": {"id": media_id, "caption": caption[:1024]}})
        await self._show(to, {"type": "image", "caption": caption, "data_url": _data_url(path, "image/png")})

    async def send_document(self, to, path: Path, caption="", filename=None):
        if not self.s.whatsapp_configured:
            return None
        path = Path(path)
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        media_id = await self._upload(path, mime)
        if not media_id:
            return None
        kind = "image" if mime.startswith("image/") else "video" if mime.startswith("video/") else "document"
        body = {"id": media_id, "caption": caption[:1024]}
        if kind == "document":
            body["filename"] = filename or path.name
        res = await self._post({"to": _digits(to), "type": kind, kind: body})
        await self._show(to, {"type": "document", "filename": filename or path.name, "caption": caption,
                              "data_url": _data_url(path, mime)})
        return ((res or {}).get("messages") or [{}])[0].get("id")

    async def send_template(self, to, name: str, body_params: list[str]):
        components = [{"type": "body", "parameters": [{"type": "text", "text": p[:1000]} for p in body_params]}] \
            if body_params else []
        await self._post({"to": _digits(to), "type": "template", "template": {
            "name": name, "language": {"code": self.s.whatsapp_template_language}, "components": components}})
        await self._show(to, {"type": "text", "text": " ".join(body_params)})

    async def send_proactive(self, to, text, last_inbound_at):
        """WhatsApp only delivers free-form text within 24h of the user's last message.
        Outside that window, use the pre-approved template from WHATSAPP_REMINDER_TEMPLATE."""
        inside = last_inbound_at and utcnow() - parse_iso(last_inbound_at) < WINDOW - timedelta(minutes=5)
        if inside:
            await self.send_text(to, text)
        elif self.s.whatsapp_reminder_template:
            await self.send_template(to, self.s.whatsapp_reminder_template, [text])
        else:
            log.warning("WHATSAPP_REMINDER_TEMPLATE is not set and the 24-hour window is closed for %s; "
                        "WhatsApp will probably not deliver this message. Create a template with one "
                        "body variable and set WHATSAPP_REMINDER_TEMPLATE in .env.", to)
            await self.send_text(to, text)

    async def download_media(self, media):
        if not media.get("id") or not self.s.whatsapp_configured:
            return None
        try:
            meta = await self.http.get(f"{self.base}/{media['id']}", headers=self._auth)
            meta.raise_for_status()
            info = meta.json()
            r = await self.http.get(info["url"], headers=self._auth)
            r.raise_for_status()
            return r.content, info.get("mime_type") or media.get("mime", "application/octet-stream")
        except Exception as e:
            log.error("Media download failed: %s", e)
            return None


def build_router(services) -> APIRouter:
    router = APIRouter()
    settings = services.settings

    async def verify(mode: str = Query(None, alias="hub.mode"),
                     token: str = Query(None, alias="hub.verify_token"),
                     challenge: str = Query(None, alias="hub.challenge")):
        import hmac
        if (mode == "subscribe" and token and settings.whatsapp_verify_token
                and hmac.compare_digest(token, settings.whatsapp_verify_token)):
            return Response(content=challenge or "", media_type="text/plain")
        raise HTTPException(403, "Verification failed")

    async def receive(request: Request):
        body = await request.body()
        if not verify_signature(settings.whatsapp_app_secret, body, request.headers.get("x-hub-signature-256")):
            log.warning("Rejected webhook with a bad or missing signature")
            raise HTTPException(403, "Invalid signature")
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "Bad JSON")
        log_statuses(data)
        for msg in parse_payload(data):
            try:
                await services.gateway.receive(msg)
            except Exception:
                log.exception("Gateway failed for %s", msg.message_id)
        return {"status": "ok"}  # always 200 quickly so Meta doesn't retry

    for path in ("/webhook/whatsapp", "/webhook"):  # /webhook kept for the earlier echo-bot setup
        router.add_api_route(path, verify, methods=["GET"])
        router.add_api_route(path, receive, methods=["POST"])
    return router
