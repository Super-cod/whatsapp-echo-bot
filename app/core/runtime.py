"""Runs one job for one customer: loads their context, runs the agent, replies, reacts."""
import asyncio
import base64
import logging
import mimetypes
import re

from app.core.agent import Agent, Outbox, Outcome
from app.core.llm import NOT_CONFIGURED_MESSAGE, LLMError, LLMNotConfigured
from app.core.tasks_util import spawn
from app.logging_setup import customer_logger
from app.util import now_iso

log = logging.getLogger(__name__)

ACK_TEXT = "Give me a minute, I'm on it."
TYPING_REFRESH_SECONDS = 20
SPLIT_RE = re.compile(r"\n\s*-{3,}\s*\n")  # the model separates multi-message replies with a '---' line
MAX_PARTS = 3
PART_DELAY_MAX = 2.5


class Runtime:
    def __init__(self, services):
        self.s = services
        self.agent = Agent(services)

    def _customer(self, job: dict):
        c = self.s.registry.get(job["customer_id"])
        if c is None:
            raise RuntimeError(f"Customer {job['customer_id']} vanished")
        return c

    async def handle_job(self, job: dict):
        customer = self._customer(job)
        ctx = self.s.context(customer)
        p = job["payload"]
        channel = self.s.channels[p["channel"]]
        outbox = Outbox(channel, customer.phone_e164)
        clog = customer_logger(customer.id, ctx.logs_dir)
        clog.info("job %s kind=%s", job["id"], job["kind"])
        ctx.extra.update(channel=p["channel"], message_id=p.get("message_id"))  # for react_to_message

        typing = asyncio.create_task(self._keep_typing(channel, customer.phone_e164, p.get("message_id")))
        try:
            if job["kind"] == "approval":
                outcome = await self.agent.resolve_approval(ctx, p["approval_id"], p["approved"], outbox)
            else:
                outcome = await self._handle_message(job, ctx, channel, outbox)
        except LLMNotConfigured:
            outcome = Outcome("failed", NOT_CONFIGURED_MESSAGE)
            self._store_reply(ctx, outcome.text)
        except LLMError as e:
            outcome = Outcome("failed", f"⚠️ The AI model returned an error, so I stopped: {e}"[:900])
            if p.get("task_id"):
                _, state = self.agent.load(ctx, p["task_id"])
                self.agent.save(ctx, p["task_id"], state, status="failed", result=outcome.text)
            self._store_reply(ctx, outcome.text)
        finally:
            typing.cancel()

        clog.info("job %s -> %s", job["id"], outcome.status)
        if outcome.text and outcome.status != "waiting_approval":
            # If they've sent more messages since this one, quote it so it's clear what we're answering.
            moved_on = p.get("db_id") and ctx.db.one(
                "SELECT 1 FROM messages WHERE role = 'user' AND id > ?", (p["db_id"],))
            await self._send_like_a_person(channel, customer.phone_e164, p.get("message_id"), outcome.text,
                                           ctx=ctx, quote=bool(moved_on))
        if p.get("message_id") and outcome.status != "waiting_approval":
            await self._react(channel, customer.phone_e164, p["message_id"], failed=outcome.status == "failed")
        if outcome.status == "done" and getattr(self.s, "memory", None):
            spawn(self.s.memory.after_task(ctx), "memory")

    async def _handle_message(self, job, ctx, channel, outbox) -> Outcome:
        p = job["payload"]
        task_id = p.get("task_id")
        command = (p.get("text") or "").strip()
        if task_id is None and command.lower().startswith("/forget") and getattr(self.s, "memory", None):
            what = command[len("/forget"):].strip()
            if not what:
                return Outcome("done", "Usage: /forget <something>  or  /forget everything")
            n = self.s.memory.forget(ctx, what)
            text = f"Forgot {n} memory item(s) matching {what!r}."
            self._store_reply(ctx, text)
            return Outcome("done", text)
        if task_id is None:
            if not self.s.llm or not self.s.llm.configured:
                raise LLMNotConfigured(NOT_CONFIGURED_MESSAGE)
            await self._absorb_quick_followups(job, ctx)
            goal, parts = await self._prepare_input(ctx, channel, p)
            if not goal and not parts:
                return Outcome("failed", "I couldn't read that message.")
            task_id = await self.agent.start_task(ctx, goal or "(see attachment)", parts, upto_id=p.get("db_id"))
            p["task_id"] = task_id
            self.s.queue.update_payload(job["id"], p)  # so a restart resumes this same task
        return await self._with_ack(self.agent.run(ctx, task_id, outbox), outbox)

    async def _keep_typing(self, channel, to: str, message_id: str | None):
        """WhatsApp hides 'typing…' after ~25s; refresh it while the job is still running."""
        if not message_id:
            return
        while True:
            await asyncio.sleep(TYPING_REFRESH_SECONDS)
            try:
                await channel.mark_read(to, message_id, typing=True)
            except Exception as e:
                log.debug("typing refresh failed: %s", e)

    async def _absorb_quick_followups(self, job, ctx):
        """People often send a thought as several quick messages ("hey" / "ek kaam tha" / "...").
        Wait a moment, then answer them together instead of replying to each one."""
        window = self.s.settings.batch_window_seconds
        p = job["payload"]
        if window <= 0 or p.get("button_id") or (p.get("text") or "").strip().startswith("/"):
            return
        await asyncio.sleep(window)
        merged = self.s.queue.absorb_followups(job)
        if not merged:
            return
        last = merged[-1]
        p["merged_message_ids"] = [p["message_id"]] + [m["message_id"] for m in merged[:-1]]
        p.update(message_id=last["message_id"], db_id=last["db_id"], text=last.get("text") or "")
        p["media"] = (p.get("media") or []) + [x for m in merged for x in (m.get("media") or [])]
        ctx.extra["message_id"] = last["message_id"]  # reactions go on the latest message
        self.s.queue.update_payload(job["id"], p)

    async def _send_like_a_person(self, channel, to: str, message_id: str | None, text: str,
                                  ctx=None, quote: bool = False):
        """Send a reply. Parts separated by a '---' line go out as separate messages,
        with a short 'typing…' pause in between, like someone typing them one by one.
        Each sent message is remembered so a later swipe-reply to it can be understood."""
        parts = [x.strip() for x in SPLIT_RE.split(text) if x.strip()] or [text]
        if len(parts) > MAX_PARTS:  # never drop text: fold the overflow into the last message
            parts = parts[:MAX_PARTS - 1] + ["\n\n".join(parts[MAX_PARTS - 1:])]
        row = ctx.db.one("SELECT MAX(id) FROM messages WHERE role = 'assistant'")[0] if ctx else None
        for i, part in enumerate(parts):
            if i:
                if message_id:
                    await channel.mark_read(to, message_id, typing=True)
                await asyncio.sleep(min(0.6 + len(part) / 60, PART_DELAY_MAX))
            sent_id = await channel.send_text(to, part, reply_to=message_id if (quote and i == 0) else None)
            if ctx and sent_id:
                ctx.db.execute("INSERT OR REPLACE INTO sent_messages (provider_id, message_row, text, created_at) "
                               "VALUES (?, ?, ?, ?)", (sent_id, row, part, now_iso()))
                if i == 0 and row:
                    ctx.db.execute("UPDATE messages SET channel_message_id = ? WHERE id = ? AND channel_message_id IS NULL",
                                   (sent_id, row))

    async def _react(self, channel, to: str, message_id: str, failed: bool):
        mode = self.s.settings.reactions
        if mode == "all" or (mode == "errors" and failed):
            await channel.send_reaction(to, message_id, "❌" if failed else "✅")

    async def _with_ack(self, coro, outbox: Outbox) -> Outcome:
        task = asyncio.ensure_future(coro)
        done, _ = await asyncio.wait({task}, timeout=self.s.settings.ack_after_seconds)
        if not done:
            await outbox.text(ACK_TEXT)
        return await task

    async def _prepare_input(self, ctx, channel, p) -> tuple[str, list]:
        """Text for the agent plus extra content parts (images). Voice notes are transcribed."""
        text, parts = p.get("text") or "", []
        for m in p.get("media") or []:
            got = await channel.download_media(m)
            if not got:
                continue
            data, mime = got
            ext = mimetypes.guess_extension(mime.split(";")[0]) or ".bin"
            path = ctx.safe_path(f"inbox/{p['message_id'][-24:]}{ext}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if m["type"] == "audio":
                from app.core.transcribe import transcribe
                said = await transcribe(self.s.settings, path)
                if said:
                    text = f"{text}\n{said}".strip() if text else said
                    ctx.db.execute("UPDATE messages SET content = ? WHERE channel_message_id = ?",
                                   (f"[voice] {said}", p["message_id"]))
                else:
                    text = text or "(The user sent a voice note, but transcription isn't set up. Tell them.)"
            elif m["type"] == "image":
                caption = m.get("caption") or ""
                text = text or caption or "(image)"
                if self.s.llm.supports_vision:
                    b64 = base64.b64encode(data).decode()
                    parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                else:
                    text += f"\n(The user sent an image saved as files/{path.relative_to(ctx.files_dir).as_posix()}, but this model can't see images.)"
        return text, parts

    @staticmethod
    def _store_reply(ctx, text):
        ctx.db.insert("INSERT INTO messages (role, content, created_at) VALUES ('assistant', ?, ?)",
                      (text, now_iso()))

    async def on_job_failure(self, job: dict, message: str):
        customer = self._customer(job)
        channel = self.s.channels.get(job["payload"].get("channel")) or self.s.channel_for(customer)
        await channel.send_text(customer.phone_e164, message)
        if job["payload"].get("message_id"):
            await self._react(channel, customer.phone_e164, job["payload"]["message_id"], failed=True)

    async def notify(self, customer, text: str) -> bool:
        """Proactive message (reminders, expiry notices) on the customer's usual channel.
        Returns True when the message was accepted for delivery; only then is it
        recorded in the chat history, so a failed send is retried instead of lost."""
        channel = self.s.channel_for(customer)
        delivered = await channel.send_proactive(customer.phone_e164, text, customer.last_inbound_at)
        if delivered:
            self.s.store.get_db(customer.id).insert(
                "INSERT INTO messages (role, content, created_at) VALUES ('assistant', ?, ?)", (text, now_iso()))
        return bool(delivered)
