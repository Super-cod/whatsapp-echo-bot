"""Agent loop, tool registry, first tools, limits, tool logs, usage."""
import asyncio
from datetime import timedelta

from app.channels.base import IncomingMessage
from app.main import build_services
from app.tools.registry import discover
from app.tools.web_fetch import WebFetch
from app.util import utcnow
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, call, text


def msg(t, mid):
    return IncomingMessage(channel="local", sender=OWNER, message_id=mid, text=t)


async def run_one(tmp_path, script, text_in="hi", **kw):
    s = build_services(make_settings(tmp_path, **kw), llm=FakeLLM(script))
    await s.start()
    await s.gateway.receive(msg(text_in, "m1"))
    await s.queue.run_until_idle()
    return s


def test_registry_discovers_tools():
    names = {t.name for t in discover()}
    assert {"set_reminder", "list_reminders", "cancel_reminder", "web_search", "web_fetch"} <= names


async def test_tool_loop_sets_reminder_and_logs(tmp_path):
    s = await run_one(tmp_path, [call("set_reminder", text="drink water", in_minutes=2), text("Done, I'll remind you.")],
                      "Remind me in 2 minutes to drink water")
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        r = ctx.db.one("SELECT * FROM reminders")
        assert r["text"] == "drink water"
        from app.util import parse_iso
        delta = parse_iso(r["due_at"]) - utcnow()
        assert timedelta(seconds=100) < delta <= timedelta(seconds=121)

        reply = s.channels["local"].texts_to(OWNER)[-1]
        assert reply.startswith("Done, I'll remind you.") and "ℹ️ Reminder saved: drink water" in reply

        log = ctx.db.one("SELECT * FROM tool_logs")
        assert log["tool"] == "set_reminder" and log["ok"] == 1
        assert ctx.db.one("SELECT COUNT(*) FROM usage")[0] == 2
        # The tool result went back to the model wrapped as untrusted content.
        tool_msg = [m for m in s.llm.calls[1]["messages"] if m["role"] == "tool"][0]
        assert tool_msg["content"].startswith('<untrusted_content source="tool:set_reminder">')
    finally:
        await s.stop()


async def test_reminder_fires_on_time(tmp_path):
    s = await run_one(tmp_path, [call("set_reminder", text="drink water", in_minutes=0.03), text("ok")])
    try:
        local = s.channels["local"]
        assert not any("⏰" in t for t in local.texts_to(OWNER))
        await asyncio.sleep(3.5)  # due after ~1.8s, scheduler ticks every 1s
        assert "⏰ Reminder: drink water" in local.texts_to(OWNER)
        ctx = s.context(s.registry.by_phone(OWNER))
        assert ctx.db.one("SELECT status FROM reminders")["status"] == "done"
    finally:
        await s.stop()


async def test_recurring_reminder_moves_forward(tmp_path):
    s = await run_one(tmp_path, [text("ok")])
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        past = (utcnow() - timedelta(minutes=5)).isoformat(timespec="seconds")
        ctx.db.insert("INSERT INTO reminders (text, due_at, recurrence) VALUES ('stretch', ?, 'daily')", (past,))
        await s.scheduler.tick()
        r = ctx.db.one("SELECT * FROM reminders")
        assert r["status"] == "active" and r["due_at"] > past
    finally:
        await s.stop()


async def test_step_limit_stops_cleanly(tmp_path):
    s = await run_one(tmp_path, lambda m, t: call("list_reminders"), max_steps=3)
    try:
        reply = s.channels["local"].texts_to(OWNER)[-1]
        assert "step limit (3 steps)" in reply
        assert len(s.llm.calls) == 3
        reactions = [e["emoji"] for e in s.channels["local"].sent if e["type"] == "reaction"]
        assert reactions[-1] == "❌"
    finally:
        await s.stop()


async def test_cost_limit_stops_cleanly(tmp_path):
    s = await run_one(tmp_path, lambda m, t: call("list_reminders"), max_cost_per_task=0.0025)
    try:
        assert "cost limit" in s.channels["local"].texts_to(OWNER)[-1]
        assert len(s.llm.calls) == 3  # 0.001 per call; stops once 0.003 >= 0.0025
    finally:
        await s.stop()


async def test_unknown_tool_is_reported_to_model(tmp_path):
    s = await run_one(tmp_path, [call("launch_rockets"), text("I can't do that.")])
    try:
        tool_msg = [m for m in s.llm.calls[1]["messages"] if m["role"] == "tool"][0]
        assert "no tool called 'launch_rockets'" in tool_msg["content"]
    finally:
        await s.stop()


async def test_web_fetch_refuses_local_addresses():
    tool = WebFetch()
    for url in ("http://localhost:8000/chat", "http://127.0.0.1/", "http://192.168.1.1/", "file:///etc/passwd"):
        assert (await tool.run(None, url=url)).startswith("Error:")


async def test_web_fetch_reports_bot_walls_instead_of_returning_them(monkeypatch):
    import app.tools.web_fetch as wf

    async def blocked(url):
        html = b"<html><head><title>Attention Required! | Cloudflare</title></head><body>Sorry, you have been blocked</body></html>"
        return url, 200, "text/html", html, "utf-8"
    monkeypatch.setattr(wf, "fetch_public", blocked)
    out = await WebFetch().run(None, url="https://example.com/page")
    assert out.startswith("Error:") and "doesn't allow automated reading" in out


async def test_web_search_falls_back_and_explains(monkeypatch, tmp_path):
    import app.tools.web_search as ws
    from types import SimpleNamespace
    calls = []

    async def tavily(client, key, q, n):
        calls.append("tavily"); raise RuntimeError("down")

    async def ddg(client, key, q, n):
        calls.append("duckduckgo"); return [("Result", "https://example.com", "snippet")]
    monkeypatch.setitem(ws.PROVIDERS, "tavily", tavily)
    monkeypatch.setitem(ws.PROVIDERS, "duckduckgo", ddg)
    ctx = SimpleNamespace(services=SimpleNamespace(settings=make_settings(tmp_path, search_provider="tavily", search_api_key="k")))
    out = await ws.WebSearch().run(ctx, query="x")
    assert calls == ["tavily", "duckduckgo"] and "https://example.com" in out


async def test_reminder_retries_when_delivery_fails(tmp_path):
    s = await run_one(tmp_path, [text("ok")])
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        past = (utcnow() - timedelta(minutes=1)).isoformat(timespec="seconds")
        ctx.db.insert("INSERT INTO reminders (text, due_at) VALUES ('call mom', ?)", (past,))

        local = s.channels["local"]
        real_send = local.send_text

        async def failing(to, text, reply_to=None):
            return None

        local.send_text = failing
        await s.scheduler.tick()
        r = ctx.db.one("SELECT * FROM reminders")
        assert r["status"] == "active" and r["failures"] == 1  # not lost, will retry
        assert not any("call mom" in t for t in local.texts_to(OWNER))

        local.send_text = real_send  # channel recovers: the reminder goes out
        await s.scheduler.tick()
        r = ctx.db.one("SELECT * FROM reminders")
        assert r["status"] == "done"
        assert "⏰ Reminder: call mom" in local.texts_to(OWNER)
        # And it is recorded in history exactly once.
        rows = ctx.db.all("SELECT * FROM messages WHERE role = 'assistant' AND content LIKE '%call mom%'")
        assert len(rows) == 1
    finally:
        await s.stop()


async def test_reminder_gives_up_after_repeated_failures(tmp_path):
    from app.core.scheduler import MAX_DELIVERY_FAILURES
    s = await run_one(tmp_path, [text("ok")])
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        past = (utcnow() - timedelta(minutes=1)).isoformat(timespec="seconds")
        ctx.db.insert("INSERT INTO reminders (text, due_at, failures) VALUES ('call mom', ?, ?)",
                      (past, MAX_DELIVERY_FAILURES - 1))
        local = s.channels["local"]

        async def failing(to, text, reply_to=None):
            return None

        local.send_text = failing
        await s.scheduler.tick()
        r = ctx.db.one("SELECT * FROM reminders")
        assert r["status"] == "failed" and r["failures"] == MAX_DELIVERY_FAILURES
    finally:
        await s.stop()
