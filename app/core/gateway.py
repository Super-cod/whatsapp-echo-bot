"""receive -> dedupe -> resolve customer -> react 👀 -> store -> enqueue. Must be fast."""
import json
import logging
import re
import time

from app.channels.base import IncomingMessage
from app.core.reaction_picker import feeling_budget_ok, should_skip
from app.core.tasks_util import spawn
from app.logging_setup import customer_logger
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
        if msg.reaction is not None:
            # A reaction isn't something to answer; just remember it so the next reply knows.
            if customer is not None:
                self._store_reaction(s.store.get_db(customer.id), msg.reply_to, msg.reaction)
            return "reaction"
        if customer is None:
            # New number: sign them up (or ignore, if registration is closed / they're blocked).
            return await s.onboarding.handle(msg)

        s.registry.touch_inbound(customer.id, msg.channel)
        channel = s.channels[msg.channel]
        # Blue ticks + "typing…" right away, like a person who has seen the message.
        spawn(channel.mark_read(customer.phone_e164, msg.message_id, typing=True), "mark-read")
        if s.settings.reactions == "all":
            spawn(channel.send_reaction(customer.phone_e164, msg.message_id, "👀"), "react-eyes")

        code = self._waiting_code(customer, msg)
        if code:
            # An OTP the agent asked for: type it straight into the site. It never reaches the model,
            # the chat history or the logs.
            spawn(self._type_code(customer, msg, code), "type-code")
            return "code"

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

        local = s.channels.get("local")
        if local is not None and msg.channel != "local":
            spawn(local.show(customer.phone_e164, {"type": "incoming", "text": content, "message_id": msg.message_id}),
                  "show-incoming")

        payload = {"channel": msg.channel, "message_id": msg.message_id, "text": text,
                   "button_id": msg.button_id, "media": msg.media, "db_id": db_id}
        kind = "message"
        decision = self._approval_decision(db, msg)
        if decision:
            kind = "approval"
            payload.update(decision)
        s.queue.enqueue(customer.id, kind, payload)
        if not decision:
            self._maybe_feel(customer, db, db_id, msg, channel)
        return "queued"

    def _maybe_feel(self, customer, db, db_id: int, msg: IncomingMessage, channel):
        """A feeling reaction (😂 🙏 🎉 …) from the local picker, right away, without asking the model."""
        s = self.s
        picker = getattr(s, "reaction_picker", None)
        if picker is None or not s.settings.feeling_reactions or s.settings.reactions == "all":
            return  # (REACTIONS=all already puts 👀 on every message)
        if should_skip(msg.text, has_media=bool(msg.media), button_id=msg.button_id,
                       yes_no_words=YES_WORDS | NO_WORDS):
            return
        spawn(self._feel(customer, db, db_id, msg, channel, picker), "feeling-reaction")

    async def _feel(self, customer, db, db_id, msg, channel, picker):
        try:
            emoji, info = await picker.apick(msg.text)
            logs_dir = self.s.store.customer_root(customer.id) / "logs"
            customer_logger(customer.id, logs_dir).debug(
                "reaction picker msg=%s -> %s %s", msg.message_id, emoji or "none", info)
            if not emoji or not feeling_budget_ok(db, self.s.settings.reaction_every, picker.feeling_emojis):
                return
            claimed = db.execute("UPDATE messages SET reaction = ? WHERE id = ? AND reaction IS NULL",
                                 (emoji, db_id)).rowcount
            if claimed:
                await channel.send_reaction(customer.phone_e164, msg.message_id, emoji)
        except Exception as e:
            log.warning("Feeling reaction skipped: %s: %s", type(e).__name__, e)

    def continue_after(self, customer, note: str, channel: str | None = None, message_id: str | None = None,
                       proactive: bool = False):
        """Pick the work back up after the user did a step themselves (solved a CAPTCHA, sent a code), or start
        work they didn't just ask for (an email alert). proactive=True sends the reply like a reminder, so
        WhatsApp still delivers it outside the 24-hour window."""
        db = self.s.store.get_db(customer.id)
        db_id = db.insert(
            "INSERT INTO messages (role, content, channel_message_id, created_at) VALUES ('user', ?, ?, ?)",
            (note, message_id, now_iso()))
        self.s.queue.enqueue(customer.id, "message", {
            "channel": channel or self.s.channel_for(customer).name, "message_id": message_id, "text": note,
            "button_id": None, "media": None, "db_id": db_id, "proactive": proactive})

    @staticmethod
    def _waiting_code(customer, msg: IncomingMessage) -> str | None:
        wait = customer.settings.get("otp_wait") or {}
        if not wait or wait.get("exp", 0) < time.time() or msg.media or not msg.text:
            return None
        if not re.fullmatch(r"\s*\d[\d\s-]{2,12}\d\s*", msg.text):
            return None
        digits = re.sub(r"\D", "", msg.text)
        return digits if 4 <= len(digits) <= 8 else None

    async def _type_code(self, customer, msg: IncomingMessage, code: str):
        wait = customer.settings.get("otp_wait") or {}
        self.s.registry.update_settings(customer.id, {"otp_wait": None})
        site = wait.get("site") or "the site"
        try:
            await self.s.browser.type_secret(self.s.context(customer), wait["element_id"], code)
            note = (f"[Sent the code from {site} (hidden). It's been typed into the code box for you. "
                    "Read the page and carry on.]")
        except Exception as e:
            log.info("Couldn't type the code for %s: %s", customer.id, type(e).__name__)
            note = (f"[Sent the code from {site} (hidden), but it couldn't be typed in: {str(e)[:150]}. "
                    "Read the page; if the code box is still there, use ask_for_code again.]")
        self.continue_after(customer, note, msg.channel, msg.message_id)

    @staticmethod
    def _store_reaction(db, target: str | None, emoji: str):
        if not target:
            return
        row = db.one("SELECT message_row FROM sent_messages WHERE provider_id = ?", (target,))
        row_id = row["message_row"] if row and row["message_row"] else None
        if row_id is None:
            row = db.one("SELECT id FROM messages WHERE channel_message_id = ?", (target,))
            row_id = row["id"] if row else None
        if row_id is not None:
            db.execute("UPDATE messages SET reaction = ? WHERE id = ? AND role = 'assistant'", (emoji or None, row_id))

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
