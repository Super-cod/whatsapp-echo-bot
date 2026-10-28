import json

from app.channels.base import IncomingMessage
from app.core.llm import LLMResponse
from app.main import build_services
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, call, text


def msg(t, mid):
    return IncomingMessage(channel="local", sender=OWNER, message_id=mid, text=t)


async def make(tmp_path, llm, **kw):
    s = build_services(make_settings(tmp_path, **kw), llm=llm)
    await s.start()
    return s


async def test_facts_are_saved_and_used_in_context(tmp_path):
    llm = FakeLLM([call("save_fact", key="favourite food", value="paneer tikka"), text("Noted!"), text("Paneer tikka.")])
    s = await make(tmp_path, llm)
    try:
        await s.gateway.receive(msg("I love paneer tikka", "m1"))
        await s.queue.run_until_idle()
        await s.gateway.receive(msg("what's my favourite food?", "m2"))
        await s.queue.run_until_idle()
        system = llm.calls[-1]["messages"][0]["content"]
        assert "favourite_food: paneer tikka" in system
    finally:
        await s.stop()


async def test_auto_fact_extraction_and_chunks(tmp_path):
    def script(messages, tools):
        if "extract durable facts" in messages[0]["content"]:
            return text(json.dumps({"facts": [{"key": "city", "value": "Pune"}]}))
        return text("Nice, Pune is lovely this time of year.")
    s = await make(tmp_path, FakeLLM(script), memory_auto_extract=True)
    try:
        await s.gateway.receive(msg("I just moved to Pune for my new job", "m1"))
        await s.queue.run_until_idle()
        from app.core.tasks_util import drain
        await drain()
        ctx = s.context(s.registry.by_phone(OWNER))
        assert ctx.db.one("SELECT value FROM facts WHERE key='city'")["value"] == "Pune"
        assert "Pune" in ctx.db.one("SELECT text FROM memory_chunks")["text"]
        found = await s.memory.search(ctx, "where did I move for the job?")
        assert found and "Pune" in found[0]
    finally:
        await s.stop()


async def test_summarisation_when_history_grows(tmp_path):
    def script(messages, tools):
        if "Summarise this conversation" in messages[0]["content"]:
            return text("SUMMARY: user chatted a lot.")
        return text("ok reply here")
    s = await make(tmp_path, FakeLLM(script), summarize_after=6, history_messages=4)
    try:
        for i in range(4):
            await s.gateway.receive(msg(f"message number {i}", f"m{i}"))
            await s.queue.run_until_idle()
        from app.core.tasks_util import drain
        await drain()
        ctx = s.context(s.registry.by_phone(OWNER))
        assert ctx.db.one("SELECT text FROM summaries")["text"].startswith("SUMMARY")
        block, covers_to = await s.memory.context_block(ctx, "anything")
        assert "SUMMARY" in block and covers_to > 0
    finally:
        await s.stop()


async def test_forget_command(tmp_path):
    s = await make(tmp_path, FakeLLM())
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        s.memory.save_fact(ctx, "girlfriend", "Riya")
        s.memory.save_fact(ctx, "city", "Pune")
        await s.gateway.receive(msg("/forget Riya", "m1"))
        await s.queue.run_until_idle()
        assert "Forgot 1" in s.channels["local"].texts_to(OWNER)[-1]
        assert [r["key"] for r in ctx.db.all("SELECT key FROM facts")] == ["city"]
        assert s.llm.calls == []  # handled without the model
    finally:
        await s.stop()


async def test_embeddings_used_when_available(tmp_path):
    class EmbedLLM(FakeLLM):
        async def embed(self, texts):
            return [[1.0, 0.0] if "cat" in t.lower() else [0.0, 1.0] for t in texts]
    s = await make(tmp_path, EmbedLLM())
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        await s.memory.add_chunk(ctx, "User: my cat is called Mochi")
        await s.memory.add_chunk(ctx, "User: I work at a bank")
        assert (await s.memory.search(ctx, "tell me about my cat"))[0].endswith("Mochi")
    finally:
        await s.stop()
