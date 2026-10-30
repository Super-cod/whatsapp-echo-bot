"""Reactions chosen by the agent, multi-message replies, no robotic notices, research guidance."""
from app.channels.base import IncomingMessage
from app.config import Settings
from app.core.agent import SYSTEM_RULES
from app.main import build_services
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, call, text


async def run(tmp_path, script, msg="hi", **kw):
    s = build_services(make_settings(tmp_path, reactions="off", **kw), llm=FakeLLM(script))
    await s.start()
    await s.gateway.receive(IncomingMessage("local", OWNER, "m1", msg))
    await s.queue.run_until_idle()
    return s


def events(s, kind):
    return [e for e in s.channels["local"].sent if e["type"] == kind]


async def test_reaction_only_reply(tmp_path):
    s = await run(tmp_path, [call("react_to_message", emoji="👍"), text("")], "ok thanks")
    try:
        assert [(e["emoji"], e["message_id"]) for e in events(s, "reaction")] == [("👍", "m1")]
        assert events(s, "text") == []  # no message, just the reaction
        ctx = s.context(s.registry.by_phone(OWNER))
        last = ctx.db.one("SELECT content FROM messages WHERE role='assistant' ORDER BY id DESC")
        assert last["content"] == "(reacted 👍)"  # remembered in history
    finally:
        await s.stop()


async def test_reaction_plus_reply(tmp_path):
    s = await run(tmp_path, [call("react_to_message", emoji="😂"), text("haha that's a good one")], "joke")
    try:
        assert [e["emoji"] for e in events(s, "reaction")] == ["😂"]
        assert [e["text"] for e in events(s, "text")] == ["haha that's a good one"]
    finally:
        await s.stop()


async def test_no_reactions_unless_the_agent_chooses(tmp_path):
    s = await run(tmp_path, [text("Sure, here it is.")])
    try:
        assert events(s, "reaction") == []
    finally:
        await s.stop()


async def test_bad_reaction_is_refused(tmp_path):
    s = await run(tmp_path, [call("react_to_message", emoji="thumbs up"), text("ok")])
    try:
        tool_msg = [m for m in s.llm.calls[1]["messages"] if m["role"] == "tool"][0]["content"]
        assert "exactly one emoji" in tool_msg and events(s, "reaction") == []
    finally:
        await s.stop()


async def test_multi_message_reply(tmp_path):
    s = await run(tmp_path, [text("Sure, 6pm works.\n---\nAlso, it might rain later ☔")])
    try:
        assert [e["text"] for e in events(s, "text")] == ["Sure, 6pm works.", "Also, it might rain later ☔"]
        # a 'typing…' moment before the second message
        assert len([e for e in events(s, "read") if e["typing"]]) >= 2
    finally:
        await s.stop()


async def test_too_many_parts_are_folded_not_dropped(tmp_path):
    s = await run(tmp_path, [text("a\n---\nb\n---\nc\n---\nd")])
    try:
        assert [e["text"] for e in events(s, "text")] == ["a", "b", "c\n\nd"]
    finally:
        await s.stop()


async def test_no_robotic_notices_by_default(tmp_path):
    assert Settings().action_notices is False
    s = await run(tmp_path, [call("set_reminder", text="drink water", in_minutes=5), text("Done, I'll ping you in 5 min 💧")],
                  action_notices=False)
    try:
        assert [e["text"] for e in events(s, "text")] == ["Done, I'll ping you in 5 min 💧"]
    finally:
        await s.stop()


def test_prompt_has_personality_and_research_rules():
    assert "saved reply_language" in SYSTEM_RULES and "How can I assist" in SYSTEM_RULES
    assert "Never tease or mock" in SYSTEM_RULES and "no bolega/bolegi" in SYSTEM_RULES
    assert "web_fetch" in SYSTEM_RULES and "Sources:" in SYSTEM_RULES
    assert "👀 (you're searching" in SYSTEM_RULES and "👍 (you're doing it)" in SYSTEM_RULES and "First step" in SYSTEM_RULES
    assert "Most messages get none" in SYSTEM_RULES and "[They reacted X to this]" in SYSTEM_RULES
