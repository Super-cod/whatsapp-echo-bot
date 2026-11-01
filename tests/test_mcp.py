"""MCP servers become agent tools: discovery, risk levels, approvals, per-customer access."""
import json
import sys
from pathlib import Path

from app.channels.base import IncomingMessage
from app.core.mcp_client import MCPManager, _clean_schema
from app.main import build_services
from app.tools.registry import ToolRegistry
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM, call, text

FAKE = str(Path(__file__).with_name("mcp_fake_server.py"))


def write_config(tmp_path, **server_overrides) -> Path:
    cfg = {"servers": {"fake": {"command": sys.executable, "args": [FAKE], **server_overrides},
                       "off": {"enabled": False, "command": "does-not-exist"}}}
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps(cfg))
    return path


async def test_tools_discovered_with_safe_risk_levels(tmp_path):
    s = make_settings(tmp_path, mcp_config=write_config(tmp_path), allow_host_mcp=True)
    (s.data_dir / "logs").mkdir(parents=True)
    mgr, reg = MCPManager(s, s.mcp_config), ToolRegistry(s, [])
    try:
        await mgr.start(reg)
        assert mgr.status["fake"].startswith("ready") and "off" not in mgr.status
        assert reg.get("fake__get_price").risk == "read"   # read-only hint -> runs freely
        assert reg.get("fake__add_note").risk == "high"    # no hint -> asks first
        assert await reg.get("fake__get_price").run(None, symbol="jio") == "JIO is trading at 1417.50"
        assert (await reg.get("fake__fail").run(None)).startswith("Error")
    finally:
        await mgr.shutdown()


async def test_broken_server_does_not_break_the_agent(tmp_path):
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"servers": {"bad": {"command": "definitely-not-a-real-command-xyz"}}}))
    s = make_settings(tmp_path, mcp_config=cfg, allow_host_mcp=True)
    (s.data_dir / "logs").mkdir(parents=True)
    mgr, reg = MCPManager(s, cfg), ToolRegistry(s, [])
    try:
        await mgr.start(reg)
        assert mgr.status["bad"].startswith("error") and reg.tools == {}
    finally:
        await mgr.shutdown()


async def test_agent_uses_mcp_tools_and_asks_before_writes(tmp_path):
    from app.tools.registry import discover
    llm = FakeLLM([call("fake__get_price", symbol="jio"), call("fake__add_note", text="buy jio"), text("Saved!")])
    s = build_services(make_settings(tmp_path, mcp_config=write_config(tmp_path), allow_host_mcp=True), llm=llm, tools=discover())
    await s.start()
    try:
        await s.mcp.start(s.tools)  # (start() also does this in the background; await it here)
        await s.gateway.receive(IncomingMessage("local", OWNER, "m1", "jio price and note it"))
        await s.queue.run_until_idle(timeout=30)
        tool_msgs = [m["content"] for m in llm.calls[1]["messages"] if m["role"] == "tool"]
        assert "JIO is trading at 1417.50" in tool_msgs[0] and tool_msgs[0].startswith("<untrusted_content")
        ask = [e for e in s.channels["local"].sent if e["type"] == "buttons"]
        assert ask and "fake → add_note" in ask[0]["text"]  # the write waits for a Yes
        await s.gateway.receive(IncomingMessage("local", OWNER, "m2", "yes"))
        await s.queue.run_until_idle(timeout=30)
        assert s.channels["local"].texts_to(OWNER)[-1] == "Saved!"
    finally:
        await s.stop()


async def test_mcp_tools_are_owner_only_by_default(tmp_path):
    from app.tools.registry import discover
    s = build_services(make_settings(tmp_path, mcp_config=write_config(tmp_path), allow_host_mcp=True), llm=FakeLLM(), tools=discover())
    await s.start()
    try:
        await s.mcp.start(s.tools)
        owner = s.context(s.registry.by_phone(OWNER))
        other = s.context(s.registry.create_customer(OTHER, "Bob"))
        names = lambda ctx: {t["function"]["name"] for t in s.tools.schemas(ctx)}
        assert "fake__get_price" in names(owner)
        assert "fake__get_price" not in names(other) and "web_search" in names(other)
    finally:
        await s.stop()


def test_schema_cleaning():
    out = _clean_schema({"$schema": "x", "properties": {"a": {"$id": "y", "type": "string"}}})
    assert out == {"type": "object", "properties": {"a": {"type": "string"}}}
    assert _clean_schema(None) == {"type": "object", "properties": {}}
