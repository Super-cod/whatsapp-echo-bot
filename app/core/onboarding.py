"""First-time sign-up: when a new number messages, ask a few questions, then create their profile.

No AI model involved (fast, free, works even if the model is down). The answers are saved
in the customer's profile (system.db, settings_json["profile"]) and as facts in their own
database, so the agent knows their name, city and what they want help with from the start.

REGISTRATION=open|closed and NEW_USERS_PER_DAY control who can sign up. Blocked numbers stay blocked.
"""
import logging
import re
from datetime import timedelta

from app.channels.base import IncomingMessage
from app.core.tasks_util import spawn
from app.util import normalize_phone, now_iso, utcnow

log = logging.getLogger(__name__)

# (key, question, required). Edit this list to ask different things.
QUESTIONS = [
    ("name", "Hi! 👋 I'm a personal assistant on WhatsApp. Let's set up your profile first, it takes 30 seconds.\n\n"
             "What's your name?", True),
    ("city", "Nice to meet you, {name}! Which city are you in? (helps me with local info and times)", False),
    ("about", "Last one: tell me a bit about yourself or what you'd like help with "
              "(work, studies, travel, reminders…). Or just say skip.", False),
]
DONE = ("All set, {name}! 🎉 Your profile is ready.\n\n"
        "Ask me anything: reminders, research, checking a PNR, notes… What can I do for you?")
NAME_AGAIN = "Just your name please 🙂"
TEXT_ONLY = "Could you type your answer? 🙂"
FULL = "Sorry, I can't take new sign-ups right now. Please try again tomorrow."

_SKIP = {"skip", "no", "nah", "nothing", "-", "na", "pass", "later"}
_GREETINGS = {"hi", "hii", "hello", "hey", "hlo", "yo", "hola", "namaste", "hi there", "hey there"}


def clean_name(text: str) -> str | None:
    t = " ".join((text or "").split()).strip(" .!,")
    t = re.sub(r"^(my name is|i am|i'm|im|this is|it's|its|mera naam|naam)\s+", "", t, flags=re.I).strip(" .!,")
    if not t or t.lower() in _GREETINGS or len(t) > 40 or len(t.split()) > 4 or not re.search(r"[^\W\d_]", t):
        return None
    return " ".join(w[:1].upper() + w[1:] for w in t.split())


class Onboarding:
    def __init__(self, services):
        self.s = services

    @staticmethod
    def _day_ago() -> str:
        return (utcnow() - timedelta(hours=24)).isoformat(timespec="seconds")

    async def handle(self, msg: IncomingMessage) -> str:
        """Called by the gateway for a sender who isn't a customer yet. Returns a status string."""
        s = self.s
        phone = normalize_phone(msg.sender)
        channel = s.channels[msg.channel]
        known = s.registry.by_phone(phone, active_only=False)
        if known is not None:  # exists but blocked
            log.warning("Message from blocked number %s ignored", phone)
            s.registry.log_unknown_sender(phone, msg.channel, msg.text)
            return "ignored"
        if s.settings.registration != "open":
            log.warning("Message from unknown number %s ignored (REGISTRATION=closed)", phone)
            s.registry.log_unknown_sender(phone, msg.channel, msg.text)
            return "ignored"

        signup = s.registry.get_signup(phone)
        spawn(channel.mark_read(phone, msg.message_id, typing=False), "mark-read")

        if signup is None:
            day_ago = self._day_ago()
            recent = s.registry.signups_started_since(day_ago) + s.registry.created_since(day_ago)
            if recent >= s.settings.new_users_per_day:
                log.warning("Sign-up limit reached; %s not onboarded", phone)
                s.registry.log_unknown_sender(phone, msg.channel, msg.text)
                await channel.send_text(phone, FULL)
                return "limit"
            s.registry.save_signup(phone, msg.channel, 0, {})
            log.info("New sign-up started: %s", phone)
            await channel.send_text(phone, QUESTIONS[0][1])
            return "onboarding"

        step, answers = signup["step"], signup["answers"]
        key, _, required = QUESTIONS[step]
        text = (msg.text or "").strip()
        if not text:
            await channel.send_text(phone, TEXT_ONLY)
            return "onboarding"

        if key == "name":
            name = clean_name(text)
            if not name:
                await channel.send_text(phone, NAME_AGAIN)
                return "onboarding"
            answers["name"] = name
        elif text.lower().strip(" .!") in _SKIP and not required:
            pass
        else:
            answers[key] = text[:500]

        step += 1
        if step < len(QUESTIONS):
            s.registry.save_signup(phone, msg.channel, step, answers)
            await channel.send_text(phone, QUESTIONS[step][1].format(**{"name": answers.get("name", ""), **answers}))
            return "onboarding"

        customer = self._create_profile(phone, msg.channel, answers)
        await channel.send_text(phone, DONE.format(name=customer.name))
        return "registered"

    def _create_profile(self, phone: str, channel: str, answers: dict):
        s = self.s
        customer = s.registry.create_customer(phone, answers["name"])
        s.store.ensure_customer(customer.id)
        profile = {"name": answers["name"], "city": answers.get("city"), "about": answers.get("about"),
                   "signed_up_at": now_iso(), "signed_up_via": channel}
        s.registry.update_settings(customer.id, {"profile": profile})
        s.registry.touch_inbound(customer.id, channel)
        db = s.store.get_db(customer.id)
        for key in ("name", "city", "about"):
            if answers.get(key):
                db.execute(
                    "INSERT INTO facts (key, value, source, updated_at) VALUES (?, ?, 'signup', ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    ({"about": "about_them"}.get(key, key), answers[key], now_iso()))
        s.registry.delete_signup(phone)
        log.info("New customer %s (%s) signed up", customer.id, customer.name)
        return customer
