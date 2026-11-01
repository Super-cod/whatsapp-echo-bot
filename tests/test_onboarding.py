"""A new number gets a short sign-up chat, then a profile and their own space."""
import json

from app.channels.base import IncomingMessage
from app.core.onboarding import DONE, FULL, NAME_AGAIN, QUESTIONS, clean_name
from app.main import build_services
from tests.conftest import make_settings
from tests.fakes import FakeLLM, text

NEW = "+919999988888"


async def started(tmp_path, **kw):
    s = build_services(make_settings(tmp_path, **{"registration": "open", **kw}),
                       llm=FakeLLM(lambda m, t: text("Hey Rahul!")))
    await s.start()
    return s


_n = 0


async def say(s, words, phone=NEW):
    global _n
    _n += 1
    status = await s.gateway.receive(IncomingMessage("local", phone, f"su{_n}", words))
    await s.queue.run_until_idle()
    return status


async def test_full_signup_creates_profile(tmp_path):
    s = await started(tmp_path)
    try:
        local = s.channels["local"]
        assert await say(s, "hi") == "onboarding"
        assert local.texts_to(NEW)[-1] == QUESTIONS[0][1]          # asks name
        assert await say(s, "hello") == "onboarding"                # a greeting isn't a name
        assert local.texts_to(NEW)[-1] == NAME_AGAIN
        await say(s, "my name is rahul sharma")
        assert local.texts_to(NEW)[-1].startswith("Nice to meet you, Rahul Sharma!")
        await say(s, "Pune")
        assert await say(s, "student, need help with exams and reminders") == "registered"
        assert local.texts_to(NEW)[-1] == DONE.format(name="Rahul Sharma")

        c = s.registry.by_phone(NEW)
        assert c and c.name == "Rahul Sharma" and c.status == "active"
        assert c.settings["profile"]["city"] == "Pune"
        assert "exams" in c.settings["profile"]["about"]
        facts = {r["key"]: r["value"] for r in s.context(c).db.all("SELECT key, value FROM facts")}
        assert facts == {"name": "Rahul Sharma", "city": "Pune",
                         "about_them": "student, need help with exams and reminders"}
        assert s.registry.get_signup(NEW) is None
        assert s.llm.calls == []  # sign-up never used the AI model

        # From now on they're a normal customer, and the agent knows who they are.
        assert await say(s, "what's my name?") == "queued"
        assert "name: Rahul Sharma" in s.llm.calls[-1]["messages"][0]["content"]
        assert local.texts_to(NEW)[-1] == "Hey Rahul!"
    finally:
        await s.stop()


async def test_optional_questions_can_be_skipped(tmp_path):
    s = await started(tmp_path)
    try:
        for words in ("hey", "Asha", "skip", "skip"):
            await say(s, words)
        c = s.registry.by_phone(NEW)
        assert c.name == "Asha" and c.settings["profile"]["city"] is None
    finally:
        await s.stop()


async def test_signup_survives_a_restart(tmp_path):
    s = await started(tmp_path)
    await say(s, "hi")
    await say(s, "Vikram")
    await s.stop()
    s2 = await started(tmp_path)
    try:
        await say(s2, "Mumbai")
        assert s2.channels["local"].texts_to(NEW)[-1] == QUESTIONS[2][1]
    finally:
        await s2.stop()


async def test_closed_registration_ignores_new_numbers(tmp_path):
    s = await started(tmp_path, registration="closed")
    try:
        assert await say(s, "hi") == "ignored"
        assert s.channels["local"].texts_to(NEW) == []
    finally:
        await s.stop()


async def test_blocked_numbers_are_not_signed_up_again(tmp_path):
    s = await started(tmp_path)
    try:
        c = s.registry.create_customer(NEW, "Spammer")
        s.registry.set_status(c.id, "blocked")
        assert await say(s, "hi") == "ignored"
        assert s.channels["local"].texts_to(NEW) == []
    finally:
        await s.stop()


async def test_daily_signup_limit(tmp_path):
    s = await started(tmp_path, new_users_per_day=2)  # the owner, created at start, counts too
    try:
        assert await say(s, "hi", "+911000000001") == "onboarding"
        assert await say(s, "hi", "+911000000002") == "limit"
        assert s.channels["local"].texts_to("+911000000002") == [FULL]
    finally:
        await s.stop()


def test_clean_name():
    assert clean_name("i'm priya") == "Priya"
    assert clean_name("Mera naam Arjun hai") is None or clean_name("Mera naam Arjun") == "Arjun"
    assert clean_name("hi") is None and clean_name("12345") is None
    assert clean_name("this is a very long message that is clearly not a name at all") is None
