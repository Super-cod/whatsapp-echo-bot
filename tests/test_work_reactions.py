"""👀 when the agent starts searching, 👍 when it starts doing something, nothing for chit-chat."""
from app.channels.base import IncomingMessage
from app.main import build_services
from app.tools.base import Tool
from app.tools.memory_tools import SaveFact
from app.tools.react import ReactToMessage
from app.tools.reminders import SetReminder
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, call, text


class FakeSearch(Tool):
    name = "web_search"
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}}
    risk = "read"
    external = True

    async def run(self, ctx, query=""):
        return "1. Some result"


async def run(tmp_path, script, msg="hi", **kw):
    s = build_services(make_settings(tmp_path, reactions="off", work_reactions=True, **kw), llm=FakeLLM(script),
                       tools=[FakeSearch(), SetReminder(), SaveFact(), ReactToMessage()])
    await s.start()
    await s.gateway.receive(IncomingMessage("local", OWNER, "m1", msg))
    await s.queue.run_until_idle()
    return s


def reactions(s):
    return [(e["emoji"], e["message_id"]) for e in s.channels["local"].sent if e["type"] == "reaction"]


async def test_search_gets_eyes(tmp_path):
    s = await run(tmp_path, [call("web_search", query="ipl score"), call("web_search", query="ipl table"),
                             text("CSK won by 4 wickets.")], "search the ipl score on google")
    try:
        assert reactions(s) == [("👀", "m1")]  # once, not per search
        row = s.context(s.registry.by_phone(OWNER)).db.one("SELECT reaction FROM messages WHERE role='user'")
        assert row["reaction"] == "👀"
    finally:
        await s.stop()


async def test_doing_something_gets_thumbs_up(tmp_path):
    s = await run(tmp_path, [call("set_reminder", text="call mom", in_minutes=30), text("Done, I'll remind you at 7.")],
                  "remind me to call mom in 30 min")
    try:
        assert reactions(s) == [("👍", "m1")]
    finally:
        await s.stop()


async def test_chit_chat_and_bookkeeping_get_nothing(tmp_path):
    s = await run(tmp_path, [call("save_fact", key="mood", value="tired"), text("Get some rest 🙂")], "so tired today")
    try:
        assert reactions(s) == []
    finally:
        await s.stop()
    s = await run(tmp_path / "b", [text("Hey! What's up?")], "hii")
    try:
        assert reactions(s) == []
    finally:
        await s.stop()


async def test_models_own_reaction_wins_and_only_one(tmp_path):
    s = await run(tmp_path, [call("react_to_message", emoji="😂"), call("web_search", query="meme"),
                             text("lol here it is")], "find that meme 😂")
    try:
        assert reactions(s) == [("😂", "m1")]
    finally:
        await s.stop()


async def test_work_reaction_then_model_reaction_is_refused(tmp_path):
    s = await run(tmp_path, [call("web_search", query="x"), call("react_to_message", emoji="🎉"), text("found it")])
    try:
        assert reactions(s) == [("👀", "m1")]
    finally:
        await s.stop()
