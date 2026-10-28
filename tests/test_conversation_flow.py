"""Swipe-replies, quoting, answering quick bursts together, time gaps, saved transcripts."""
import json
from datetime import timedelta

import httpx
from fastapi.testclient import TestClient

from app.channels.base import IncomingMessage
from app.channels.whatsapp import WhatsAppChannel, parse_payload
from app.main import build_services, create_app
from app.util import utcnow
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, text


def msg(t, mid, reply_to=None):
    return IncomingMessage("local", OWNER, mid, t, reply_to=reply_to)


async def started(tmp_path, llm, **kw):
    s = build_services(make_settings(tmp_path, reactions="off", **kw), llm=llm)
    await s.start()
    return s


def texts(s):
    return [e for e in s.channels["local"].sent if e["type"] == "text"]


async def test_swipe_reply_to_agent_message_is_understood(tmp_path):
    llm = FakeLLM([text("Reminder set for 6pm."), text("It means I'll ping you at 6.")])
    s = await started(tmp_path, llm)
    try:
        await s.gateway.receive(msg("remind me at 6", "m1"))
        await s.queue.run_until_idle()
        agent_msg_id = texts(s)[0]["message_id"]
        await s.gateway.receive(msg("Means?", "m2", reply_to=agent_msg_id))
        await s.queue.run_until_idle()
        seen = llm.calls[1]["messages"][-1]["content"]
        assert seen == '[Replying to: "Reminder set for 6pm."] Means?'
        ctx = s.context(s.registry.by_phone(OWNER))
        assert ctx.db.one("SELECT content FROM messages WHERE channel_message_id='m2'")["content"] == seen
        # the agent's reply row knows its provider id, and every sent part is remembered
        assert ctx.db.one("SELECT COUNT(*) FROM sent_messages")[0] == 2
    finally:
        await s.stop()


async def test_swipe_reply_to_own_message(tmp_path):
    llm = FakeLLM(lambda m, t: text("ok"))
    s = await started(tmp_path, llm)
    try:
        await s.gateway.receive(msg("my flight is AI 302", "m1"))
        await s.queue.run_until_idle()
        await s.gateway.receive(msg("what time does this leave?", "m2", reply_to="m1"))
        await s.queue.run_until_idle()
        assert llm.calls[1]["messages"][-1]["content"].startswith('[Replying to: "my flight is AI 302"]')
    finally:
        await s.stop()


async def test_quick_messages_are_answered_together(tmp_path):
    llm = FakeLLM(lambda m, t: text("Got it, checking gold rate"))
    s = await started(tmp_path, llm, batch_window_seconds=0.6)
    try:
        for i, t_ in enumerate(["hey", "ek kaam tha", "gold rate check kar"]):
            await s.gateway.receive(msg(t_, f"m{i}"))
        await s.queue.run_until_idle()
        assert len(llm.calls) == 1  # one answer for the whole burst
        users = [m["content"] for m in llm.calls[0]["messages"] if m["role"] == "user"]
        assert users[-3:] == ["hey", "ek kaam tha", "gold rate check kar"]
        assert [e["text"] for e in texts(s)] == ["Got it, checking gold rate"]
        jobs = s.registry.db.execute("SELECT status, error FROM jobs ORDER BY id").fetchall()
        assert [j["status"] for j in jobs] == ["done", "done", "done"]
        assert jobs[1]["error"] == "merged into job 1"
    finally:
        await s.stop()


async def test_reply_quotes_message_when_chat_moved_on(tmp_path):
    llm = FakeLLM(lambda m, t: text("answer"), delay=0.4)
    s = await started(tmp_path, llm)
    try:
        await s.gateway.receive(msg("first question", "m1"))
        await s.gateway.receive(msg("second question", "m2"))  # arrives while the first is being answered
        await s.queue.run_until_idle()
        sent = texts(s)
        assert sent[0]["reply_to"] == "m1"   # quoted: the chat had moved on
        assert sent[1]["reply_to"] is None   # latest message: no quote needed
    finally:
        await s.stop()


async def test_agent_notices_long_gap(tmp_path):
    llm = FakeLLM(lambda m, t: text("hey, welcome back"))
    s = await started(tmp_path, llm)
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        old = (utcnow() - timedelta(hours=9)).isoformat(timespec="seconds")
        ctx.db.insert("INSERT INTO messages (role, content, created_at) VALUES ('user', 'good night', ?)", (old,))
        ctx.db.insert("INSERT INTO messages (role, content, created_at) VALUES ('assistant', 'gn!', ?)", (old,))
        await s.gateway.receive(msg("good morning", "m1"))
        await s.queue.run_until_idle()
        assert "quiet for about 9 hours" in llm.calls[0]["messages"][0]["content"]
    finally:
        await s.stop()


def test_whatsapp_swipe_reply_and_quoted_send(tmp_path):
    data = {"entry": [{"changes": [{"value": {"messages": [{
        "from": "911111111111", "id": "wamid.B", "type": "text", "text": {"body": "Means?"},
        "context": {"from": "15551824424", "id": "wamid.A"}}]}}]}]}
    assert parse_payload(data)[0].reply_to == "wamid.A"

    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"messages": [{"id": "wamid.OUT"}]})
    settings = make_settings(tmp_path, whatsapp_token="t", whatsapp_phone_number_id="1",
                             whatsapp_verify_token="v", whatsapp_app_secret="s")
    ch = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    import asyncio
    out_id = asyncio.run(ch.send_text(OWNER, "hello", reply_to="wamid.A"))
    assert out_id == "wamid.OUT" and sent[0]["context"] == {"message_id": "wamid.A"}


def test_transcript_page(tmp_path):
    settings = make_settings(tmp_path)
    services = build_services(settings, llm=FakeLLM(lambda m, t: text("Namaste!")))
    with TestClient(create_app(settings, services)) as c:
        with c.websocket_connect(f"/chat/ws?token={settings.admin_token}&phone={OWNER}") as ws:
            ws.send_text(json.dumps({"type": "text", "text": "hello"}))
            for _ in range(5):
                if json.loads(ws.receive_text())["type"] == "text":
                    break
        assert c.get("/admin/history").status_code == 403
        r = c.get("/admin/history", params={"phone": OWNER, "token": settings.admin_token})
    assert r.status_code == 200 and "Owner: hello" in r.text and "Agent: Namaste!" in r.text
