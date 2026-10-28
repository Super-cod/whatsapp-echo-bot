"""receive -> dedupe -> resolve customer -> react 👀 -> store -> enqueue. Must be fast."""
import json
import logging

from app.channels.base import IncomingMessage
from app.core.tasks_util import spawn
from app.util import now_iso

log = logging.getLogger(__name__)

YES_WORDS = {"yes", "y", "approve", "ok", "okay", "haan", "ha", "👍"}
NO_WORDS = {"no", "n", "reject", "cancel", "nahi", "na", "👎"}


class Gateway:
    def __init__(self, services):
        self.s = services

    async def receive(self, msg: IncomingMessage) -> str:
        s = self.s
        if not s.registry.mark_processed(f"{msg.channel}:{msg.message_id}"):
            log.info("Duplicate delivery %s ignored", msg.message_id)
            return "duplicate"

        customer = s.registry.by_phone(msg.sender)
        if customer is None:
            log.warning("Message from unknown/blocked number %s on %s ignored", msg.sender, msg.channel)
            s.registry.log_unknown_sender(msg.sender, msg.channel, msg.text)
            return "ignored"

        s.registry.touch_inbound(customer.id, msg.channel)
        channel = s.channels[msg.channel]
        # Blue ticks + "typing…" right away, like a person who has seen the message.
        spawn(channel.mark_read(customer.phone_e164, msg.message_id, typing=True), "mark-read")
        if s.settings.reactions == "all":
            spawn(channel.send_reaction(customer.phone_e164, msg.message_id, "👀"), "react-eyes")

        db = s.store.get_db(customer.id)
        text = msg.text
        quoted = self._quoted_text(db, msg.reply_to)
        if quoted and text:
            # Swipe-reply: keep which message they meant, in history and for the agent.
            text = f'[Replying to: "{quoted}"] {text}'
        content = text or ("[button] " + msg.button_id if msg.button_id else "")
        if msg.media and not content:
            content = f"[{msg.media[0]['type']}]"
        db_id = db.insert(
            "INSERT INTO messages (role, content, media_json, channel_message_id, created_at) VALUES ('user', ?, ?, ?, ?)",
            (content, json.dumps(msg.media) if msg.media else None, msg.message_id, now_iso()))

        payload = {"channel": msg.channel, "message_id": msg.message_id, "text": text,
                   "button_id": msg.button_id, "media": msg.media, "db_id": db_id}
        kind = "message"
        decision = self._approval_decision(db, msg)
        if decision:
            kind = "approval"
            payload.update(decision)
        s.queue.enqueue(customer.id, kind, payload)
        return "queued"

    @staticmethod
    def _quoted_text(db, reply_to: str | None, limit: int = 300) -> str | None:
        """Text of the message the user swiped to reply to: one of ours, or one of their own."""
        if not reply_to:
            return None
        row = db.one("SELECT text FROM sent_messages WHERE provider_id = ?", (reply_to,))
        if row is None:
            row = db.one("SELECT content AS text FROM messages WHERE channel_message_id = ?", (reply_to,))
        if row is None:
            return None
        quoted = " ".join(row["text"].split())
        return quoted if len(quoted) <= limit else quoted[:limit] + "…"

    @staticmethod
    def _approval_decision(db, msg: IncomingMessage) -> dict | None:
        """A Yes/No button tap, or a plain 'yes'/'no' when exactly one approval is pending."""
        if msg.button_id and msg.button_id.startswith("appr:"):
            try:
                _, aid, answer = msg.button_id.split(":")
                return {"approval_id": int(aid), "approved": answer == "yes"}
            except ValueError:
                return None
        word = (msg.text or "").strip().lower().rstrip(".!")
        if word in YES_WORDS or word in NO_WORDS:
            pending = db.all("SELECT id FROM approvals WHERE status = 'pending'")
            if len(pending) == 1:
                return {"approval_id": pending[0]["id"], "approved": word in YES_WORDS}
        return None
