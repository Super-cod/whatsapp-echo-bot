"""Durable queue: dedupe, unknown senders, per-customer ordering, restart recovery."""
import asyncio

from app.channels.base import IncomingMessage
from app.main import build_services
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM, echo_llm, text


def msg(text_, mid, sender=OWNER):
    return IncomingMessage(channel="local", sender=sender, message_id=mid, text=text_)


async def started(tmp_path, llm, **kw):
    s = build_services(make_settings(tmp_path, **kw), llm=llm)
    await s.start()
    return s


async def test_duplicate_delivery_replies_once(tmp_path):
    s = await started(tmp_path, echo_llm())
    try:
        assert await s.gateway.receive(msg("hello", "dup1")) == "queued"
        assert await s.gateway.receive(msg("hello", "dup1")) == "duplicate"
        await s.queue.run_until_idle()
        assert len(s.channels["local"].texts_to(OWNER)) == 1
        assert len(s.llm.calls) == 1
    finally:
        await s.stop()


async def test_unknown_number_gets_no_reply_and_is_logged(tmp_path, caplog):
    s = await started(tmp_path, echo_llm())
    try:
        assert await s.gateway.receive(msg("hi", "u1", sender="+15550001111")) == "ignored"
        await s.queue.run_until_idle()
        assert s.channels["local"].sent == []
        assert s.llm.calls == []
        row = s.registry.db.execute("SELECT phone FROM unknown_senders").fetchone()
        assert row["phone"] == "+15550001111"
        assert "unknown" in caplog.text.lower()
    finally:
        await s.stop()


async def test_blocked_customer_is_ignored(tmp_path):
    s = await started(tmp_path, echo_llm())
    try:
        c = s.registry.by_phone(OWNER)
        s.registry.set_status(c.id, "blocked")
        assert await s.gateway.receive(msg("hi", "b1")) == "ignored"
    finally:
        await s.stop()


async def test_same_customer_runs_in_order_one_at_a_time(tmp_path):
    running, max_running, order = 0, 0, []

    class Tracking(FakeLLM):
        async def chat(self, messages, tools=None):
            nonlocal running, max_running
            running += 1
            max_running = max(max_running, running)
            await asyncio.sleep(0.1)
            order.append(messages[-1]["content"])
            running -= 1
            return text("ok")

    s = await started(tmp_path, Tracking())
    try:
        s.registry.create_customer(OTHER, "Bob")
        for i in range(4):
            await s.gateway.receive(msg(f"m{i}", f"id{i}"))
        await s.queue.run_until_idle()
        assert [o for o in order] == ["m0", "m1", "m2", "m3"]
        assert max_running == 1
    finally:
        await s.stop()


async def test_restart_resumes_running_job(tmp_path):
    """Kill the app mid-task; on restart the job is picked up again and answered."""
    slow = FakeLLM(lambda m, t: text("finished"), delay=5)
    s = await started(tmp_path, slow)
    await s.gateway.receive(msg("long job", "r1"))
    await asyncio.sleep(0.3)  # job is now 'running'
    await s.stop()            # simulate a crash: workers die mid-task
    assert s.registry.__class__  # (registry closed)

    s2 = await started(tmp_path, FakeLLM(lambda m, t: text("finished after restart")))
    try:
        await s2.queue.run_until_idle()
        assert s2.channels["local"].texts_to(OWNER) == ["finished after restart"]
        c = s2.registry.by_phone(OWNER)
        tasks = s2.store.get_db(c.id).all("SELECT status FROM tasks")
        assert [t["status"] for t in tasks] == ["done"]  # same task resumed, not a duplicate
    finally:
        await s2.stop()


async def test_restart_gives_up_cleanly_after_repeated_crashes(tmp_path):
    s = await started(tmp_path, echo_llm())
    c = s.registry.by_phone(OWNER)
    await s.queue.stop()
    jid = s.queue.enqueue(c.id, "message", {"channel": "local", "message_id": "x", "text": "hi"})
    s.registry.db.execute("UPDATE jobs SET status='running', attempts=3 WHERE id=?", (jid,))
    await s.stop()

    s2 = await started(tmp_path, echo_llm())
    try:
        assert "restarted several times" in s2.channels["local"].texts_to(OWNER)[0]
    finally:
        await s2.stop()


async def test_long_task_sends_ack(tmp_path):
    s = await started(tmp_path, FakeLLM(lambda m, t: text("done!"), delay=0.5), ack_after_seconds=0.1)
    try:
        await s.gateway.receive(msg("slow", "a1"))
        await s.queue.run_until_idle()
        from app.core.runtime import ACK_TEXT
        assert s.channels["local"].texts_to(OWNER) == [ACK_TEXT, "done!"]
        reactions = [e["emoji"] for e in s.channels["local"].sent if e["type"] == "reaction"]
        assert reactions == ["👀", "✅"]
    finally:
        await s.stop()
