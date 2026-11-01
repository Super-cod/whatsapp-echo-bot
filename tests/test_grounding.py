"""Regression tests from the 28-29 Oct chat: made-up prices, claimed-but-not-done actions, internal errors
shown to the user, and the 6E935 / 6E953 mix-up."""
import httpx

from app.channels.base import IncomingMessage
from app.channels.whatsapp import WhatsAppChannel
from app.core.grounding import check, flight_number_note
from app.core.llm import LLMError
from app.core.runtime import FAILED_TEXT
from app.main import build_services
from app.tools.base import Tool
from app.tools.reminders import SetReminder
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, call, text


def tool_msg(name, content):
    return {"role": "tool", "name": name, "tool_call_id": "c1",
            "content": f'<untrusted_content source="tool:{name}">\n{content}\n</untrusted_content>'}


SYSTEM = {"role": "system", "content": "rules\n\nSummary of earlier conversation:\nJio closed at ₹1,417.50."}
ASK = {"role": "user", "content": "What rate did Jio close at today?"}


def test_price_without_a_tool_result_is_flagged():
    failed = [SYSTEM, ASK, tool_msg("web_search", "Error: search provider down")]
    problems = check("Couldn't fetch today's, but last time it closed around ₹1,417.50.", failed)
    assert len(problems) == 1 and "₹1,417.50" in problems[0]
    grounded = [SYSTEM, ASK, tool_msg("web_fetch", "RELIANCE JIO ... Close 1417.50 INR (as of 15:30)")]
    assert check("Jio closed at ₹1,417.50 today (as of 3:30 PM, nseindia.com).", grounded) == []
    assert check("It was 18% of the price you said, 500 rupees", [{"role": "user", "content": "500 rupees, 18%"}]) == []


def test_internal_errors_are_flagged():
    problems = check("Bhai mera search tool abhi rate-limited chal raha hai.", [ASK])
    assert problems and "internal details" in problems[0]
    assert check("My browser sandbox isn't running right now.", [ASK])
    assert check("I couldn't reach IndiGo just now. Here's their status page: https://goindigo.in", [ASK]) == []


def test_actions_need_the_tool_that_does_them():
    assert check("Done, reminder set for 11:00 PM.", [ASK])
    assert check("Bana diya todo-list aaj ke liye!", [ASK])
    assert check("Done, reminder set for 11:00 PM.", [ASK, tool_msg("set_reminder", "Reminder #2 set for Thu 23:00")]) == []
    assert check("Done, reminder set.", [ASK, tool_msg("set_reminder", "Error: time is in the past")])
    assert check("Your flight is at 2:45 AM. Shall I set a reminder for 11 PM?", [ASK]) == []


def test_typed_flight_number_vs_saved_one():
    saved = "What you know about the user:\n- flight: IndiGo 6E953 BLR-DEL, 30 Oct 02:45"
    assert "6E953" in flight_number_note("Check my PNR 6e935", saved)
    assert flight_number_note("Check 6E953 status", saved) is None
    assert flight_number_note("what's up", saved) is None
    assert flight_number_note("check 6E 935", "nothing saved") is None


class FailingSearch(Tool):
    name = "web_search"
    parameters = {"type": "object", "properties": {"query": {"type": "string"}}}
    risk = "read"
    external = True

    async def run(self, ctx, query=""):
        return "Error: search provider down"


async def run(tmp_path, llm, msg, tools=()):
    s = build_services(make_settings(tmp_path), llm=llm, tools=list(tools))
    await s.start()
    await s.gateway.receive(IncomingMessage("local", OWNER, "m1", msg))
    await s.queue.run_until_idle()
    return s


async def test_made_up_price_is_rewritten_before_sending(tmp_path):
    llm = FakeLLM([call("web_search", query="jio closing price"),
                   text("Couldn't fetch today's data, but it closed around ₹1,417.50 last time."),
                   text("I couldn't check Jio's price just now. Live price: https://www.nseindia.com")])
    s = await run(tmp_path, llm, "Jio closing price today?", [FailingSearch()])
    try:
        sent = s.channels["local"].texts_to(OWNER)
        assert sent == ["I couldn't check Jio's price just now. Live price: https://www.nseindia.com"]
        assert "Check before sending" in str(llm.calls[-1]["messages"][-1]["content"])
    finally:
        await s.stop()


async def test_claimed_reminder_gets_really_set(tmp_path):
    llm = FakeLLM([text("Done, reminder set for 11 PM."), call("set_reminder", text="flight", in_minutes=60),
                   text("Reminder set for 11:00 PM tonight.")])
    s = await run(tmp_path, llm, "remind me about my flight in an hour", [SetReminder()])
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        assert ctx.db.one("SELECT COUNT(*) FROM reminders")[0] == 1
        assert s.channels["local"].texts_to(OWNER)[-1].startswith("Reminder set for 11:00 PM tonight.")
    finally:
        await s.stop()


async def test_only_one_rewrite_round(tmp_path):
    llm = FakeLLM([text("Done, reminder set."), text("Done, reminder set!")])
    s = await run(tmp_path, llm, "remind me", [SetReminder()])
    try:
        assert len(llm.calls) == 2 and s.channels["local"].texts_to(OWNER)[-1] == "Done, reminder set!"
    finally:
        await s.stop()


async def test_model_errors_never_reach_the_user(tmp_path):
    def boom(messages, tools):
        raise LLMError("litellm.Timeout: Connection timed out. Timeout passed=60.0")
    s = await run(tmp_path, FakeLLM(boom), "hi")
    try:
        sent = s.channels["local"].texts_to(OWNER)
        assert sent == [FAILED_TEXT] and "litellm" not in str(sent)
    finally:
        await s.stop()


async def test_flight_mixup_note_goes_in_the_prompt(tmp_path):
    llm = FakeLLM([text("6E935 or 6E953? Your ticket says 6E953.")])
    s = build_services(make_settings(tmp_path), llm=llm, tools=[])
    await s.start()
    try:
        s.memory.save_fact(s.context(s.registry.by_phone(OWNER)), "flight", "IndiGo 6E953, 30 Oct 02:45")
        await s.gateway.receive(IncomingMessage("local", OWNER, "m1", "Check my PNR 6e935"))
        await s.queue.run_until_idle()
        assert "they wrote 6E935, but their saved details show 6E953" in llm.calls[0]["messages"][0]["content"]
    finally:
        await s.stop()


async def test_whatsapp_send_retries_overload_but_not_bad_requests(tmp_path):
    hits = []

    def handler(req):
        hits.append(req)
        if len(hits) < 3:
            return httpx.Response(503, json={"error": "busy"})
        return httpx.Response(200, json={"messages": [{"id": "wamid.ok"}]})
    s = make_settings(tmp_path, whatsapp_token="t", whatsapp_phone_number_id="1", whatsapp_app_secret="x",
                      whatsapp_verify_token="v")
    ch = WhatsAppChannel(s, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    assert await ch.send_text("+911234567890", "hi") == "wamid.ok" and len(hits) == 3

    hits.clear()
    bad = WhatsAppChannel(s, httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: hits.append(r) or httpx.Response(400, json={"error": "bad"}))))
    assert await bad.send_text("+911234567890", "hi") is None and len(hits) == 1


def test_replies_use_whatsapp_formatting_not_markdown():
    from app.util import whatsapp_text
    md = ("Found these:\n\n- **Citi:** Virtual interview today.\n- **Miphi:** Test at 3:30 PM, ID `h3c5e9i1`.\n\n"
          "## Links\nApply at [the portal](https://neopat.example.com).")
    assert whatsapp_text(md) == ("Found these:\n\n• Citi: Virtual interview today.\n• Miphi: Test at 3:30 PM, ID h3c5e9i1.\n\n"
                                 "*Links*\nApply at the portal: https://neopat.example.com.")
    assert whatsapp_text("That's *really* good") == "That's *really* good"  # WhatsApp bold stays


async def test_markdown_never_reaches_whatsapp(tmp_path):
    s = await run(tmp_path, FakeLLM([text("**Done.** See [this](https://x.com)")]), "hi")
    try:
        assert s.channels["local"].texts_to(OWNER) == ["*Done.* See this: https://x.com"]
    finally:
        await s.stop()
