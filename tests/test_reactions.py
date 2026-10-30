"""Reactions stay rare (a budget in code, not just the prompt), and the bot notices the user's reactions."""
import json

from app.channels.base import IncomingMessage
from app.channels.whatsapp import parse_payload
from app.main import build_services
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, call, text


def always_react(messages, tools):
    """Tries to react to every single message, like an over-eager model."""
    if not tools:
        return text("ok")  # memory extraction etc.
    if messages[-1]["role"] == "user":
        return call("react_to_message", emoji="👀")
    return text("here you go")


async def services(tmp_path, script, **kw):
    s = build_services(make_settings(tmp_path, reactions="off", **kw), llm=FakeLLM(script))
    await s.start()
    return s


async def say(s, mid, msg="look this up"):
    await s.gateway.receive(IncomingMessage("local", OWNER, mid, msg))
    await s.queue.run_until_idle()


def reactions(s):
    return [e["message_id"] for e in s.channels["local"].sent if e["type"] == "reaction"]


async def test_over_eager_model_reacts_at_most_once_per_four_messages(tmp_path):
    s = await services(tmp_path, always_react)
    try:
        for i in range(1, 10):
            await say(s, f"m{i}")
        assert reactions(s) == ["m1", "m5", "m9"]
        # Refused reactions still get a real text reply, never silence or 🤔.
        texts = [e["text"] for e in s.channels["local"].sent if e["type"] == "text"]
        assert texts == ["here you go"] * 9
    finally:
        await s.stop()


async def test_whole_reply_reaction_is_not_limited(tmp_path):
    def script(messages, tools):
        if not tools:
            return text("ok")
        if messages[-1]["role"] == "user":
            return call("react_to_message", emoji="👍", whole_reply=True)
        return text("")
    s = await services(tmp_path, script)
    try:
        await say(s, "m1", "ok thanks")
        await say(s, "m2", "gn")
        assert reactions(s) == ["m1", "m2"]
        assert not [e for e in s.channels["local"].sent if e["type"] == "text"]
    finally:
        await s.stop()


async def test_one_reaction_per_message(tmp_path):
    def script(messages, tools):
        if not tools:
            return text("ok")
        n_tool = sum(1 for m in messages if m["role"] == "tool")
        return call("react_to_message", emoji="😂") if n_tool < 2 else text("lol")
    s = await services(tmp_path, script)
    try:
        await say(s, "m1", "joke")
        assert reactions(s) == ["m1"]
    finally:
        await s.stop()


def test_whatsapp_reaction_is_parsed():
    data = {"entry": [{"changes": [{"value": {"messages": [
        {"from": "911111111111", "id": "wamid.R", "type": "reaction",
         "reaction": {"message_id": "wamid.out1", "emoji": "❤️"}}]}}]}]}
    [msg] = parse_payload(data)
    assert msg.reaction == "❤️" and msg.reply_to == "wamid.out1" and msg.text == ""


async def test_user_reaction_is_remembered_not_answered(tmp_path):
    llm_seen = []

    def script(messages, tools):
        if tools:  # the agent itself, not memory extraction
            llm_seen.append(list(messages))
        return text("Should I book the 7am one?")
    s = await services(tmp_path, script)
    try:
        await say(s, "m1", "find me a train to pune")
        ch = s.channels["local"]
        sent_text = [e for e in ch.sent if e["type"] == "text"]
        ctx = s.context(s.registry.by_phone(OWNER))
        provider_id = ctx.db.one("SELECT provider_id FROM sent_messages")[0]
        calls_before, sent_before = len(llm_seen), len(ch.sent)

        assert await s.gateway.receive(IncomingMessage("local", OWNER, "r1", reaction="👍", reply_to=provider_id)) == "reaction"
        await s.queue.run_until_idle()
        assert len(llm_seen) == calls_before and len(ch.sent) == sent_before  # no reply, no read receipt
        row = ctx.db.one("SELECT reaction FROM messages WHERE role='assistant' ORDER BY id DESC")
        assert row["reaction"] == "👍"

        await say(s, "m2", "and the return?")
        history = [m for m in llm_seen[-1] if m["role"] == "assistant"]
        assert history[-1]["content"].endswith("[They reacted 👍 to this]")

        # Removing the reaction clears it; a stranger's reaction is ignored.
        await s.gateway.receive(IncomingMessage("local", OWNER, "r2", reaction="", reply_to=provider_id))
        assert ctx.db.one("SELECT COUNT(*) FROM messages WHERE reaction IS NOT NULL")[0] == 0
        assert await s.gateway.receive(IncomingMessage("local", "+15550001111", "r3", reaction="😂",
                                                       reply_to=provider_id)) == "reaction"
        assert s.registry.by_phone("+15550001111") is None
        assert sent_text
    finally:
        await s.stop()
