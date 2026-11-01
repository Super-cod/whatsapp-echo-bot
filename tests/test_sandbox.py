"""Per-customer sandboxes: each customer's tools run in their own container, nothing on the PC."""
import json
import sys
from pathlib import Path

from app.channels.base import IncomingMessage
from app.main import build_services
from app.sandbox import DockerSandbox
from app.tools.registry import discover
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM, call, text

FAKE = str(Path(__file__).with_name("mcp_fake_server.py"))


class FakeSandbox:
    """Stands in for Docker: 'containers' are just labels, the server runs as a local process."""

    def __init__(self, problem=None):
        self.problem, self.ensured, self.stopped = problem, [], []

    async def check(self):
        return self.problem

    async def ensure(self, customer_id, workspace):
        self.ensured.append((customer_id, Path(workspace)))
        return f"agent-sbx-{customer_id}"

    def exec_command(self, container, command, args, env):
        return sys.executable, [FAKE], {"SBX_NAME": container, **env}

    async def stop(self, customer_id):
        self.stopped.append(customer_id)

    async def stop_all(self):
        self.stopped.append("*")


def config(tmp_path, servers) -> Path:
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"servers": servers}))
    return path


async def started(tmp_path, servers, sandbox, llm=None, **kw):
    s = build_services(make_settings(tmp_path, mcp_config=config(tmp_path, servers), **kw),
                       llm=llm or FakeLLM(), tools=discover())
    s.mcp.sandbox = sandbox
    await s.start()
    await s.mcp.start(s.tools)
    return s


async def test_each_customer_gets_their_own_sandboxed_server(tmp_path):
    sbx = FakeSandbox()
    s = await started(tmp_path, {"box": {"sandbox": True, "command": "ignored"}}, sbx)
    try:
        assert s.mcp.status["box"].startswith("ready") and "one sandbox per user" in s.mcp.status["box"]
        a = s.context(s.registry.by_phone(OWNER))
        b = s.context(s.registry.create_customer(OTHER, "Bob"))
        who = s.tools.get("box__whoami")
        assert who.allowed_for(b)  # sandboxed tools are for everyone
        out_a, out_b = await who.run(a), await who.run(b)
        assert out_a.startswith(f"agent-sbx-{a.customer_id}") and out_b.startswith(f"agent-sbx-{b.customer_id}")
        assert out_a.split("pid=")[1] != out_b.split("pid=")[1]  # separate server processes
        # Each sandbox was given only that customer's own folder.
        workspaces = {cid: ws for cid, ws in sbx.ensured if cid != "discovery"}
        assert workspaces == {a.customer_id: a.files_dir, b.customer_id: b.files_dir}
        # Second call reuses the same session (same process).
        assert (await who.run(a)) == out_a
    finally:
        await s.stop()
    assert "*" in sbx.stopped  # all sandboxes stopped on shutdown


async def test_host_servers_are_refused_by_default(tmp_path):
    s = await started(tmp_path, {"host": {"command": sys.executable, "args": [FAKE]}}, FakeSandbox())
    try:
        assert s.mcp.status["host"].startswith("refused")
        assert s.tools.get("host__whoami") is None
    finally:
        await s.stop()


async def test_sandbox_not_ready_is_reported_not_fatal(tmp_path):
    s = await started(tmp_path, {"box": {"sandbox": True, "command": "x"}},
                      FakeSandbox(problem="Docker is not running (start Docker Desktop)"))
    try:
        assert s.mcp.status["box"] == "waiting: Docker is not running (start Docker Desktop)"
        assert s.tools.get("box__whoami") is None
    finally:
        await s.stop()


async def test_agent_conversation_uses_customers_own_sandbox(tmp_path):
    sbx = FakeSandbox()
    llm = FakeLLM([call("box__whoami"), text("done")])
    s = await started(tmp_path, {"box": {"sandbox": True, "command": "x"}}, sbx, llm=llm)
    try:
        bob = s.registry.create_customer(OTHER, "Bob")
        await s.gateway.receive(IncomingMessage("local", OTHER, "m1", "who are you?"))
        await s.queue.run_until_idle(timeout=30)
        result = [m["content"] for m in llm.calls[1]["messages"] if m["role"] == "tool"][0]
        assert f"agent-sbx-{bob.id}" in result
    finally:
        await s.stop()


def test_docker_sandbox_is_locked_down(tmp_path):
    settings = make_settings(tmp_path)
    args = DockerSandbox(settings).run_args("abc123def456", tmp_path / "files")
    joined = " ".join(args)
    for flag in ("--cap-drop ALL", "--security-opt no-new-privileges", "--read-only", "--user 1000:1000",
                 "--pids-limit 512", "--memory 1536m", "host.docker.internal:0.0.0.0",
                 "--network agent-net-abc123def456", "-p 127.0.0.1::3000"):
        assert flag in joined
    mounts = [args[i + 1] for i, a in enumerate(args) if a == "-v"]
    assert mounts == [f"{(tmp_path / 'files').resolve()}:/workspace:rw"]  # their folder, nothing else
    assert "--privileged" not in args and "/var/run/docker.sock" not in joined
    # Each customer's browser has its own secret; another customer's sandbox can't guess it.
    sbx = DockerSandbox(settings)
    assert f"PW_SECRET={sbx.browser_secret('abc123def456')}" in joined
    assert sbx.browser_secret("abc123def456") != sbx.browser_secret("zzz999yyy888")


def test_container_env_stays_inside(tmp_path):
    exe, args, host_env = DockerSandbox(make_settings(tmp_path)).exec_command(
        "agent-sbx-x", "mcp-server-fetch", [], {"API_KEY": "k"})
    assert args[:4] == ["exec", "-i", "-e", "API_KEY=k"] and host_env == {}


async def test_browser_off_by_default(tmp_path):
    s = build_services(make_settings(tmp_path, browser_customers="none"), llm=FakeLLM())
    await s.start()
    try:
        names = {t["function"]["name"] for t in s.tools.schemas(s.context(s.registry.by_phone(OWNER)))}
        assert not any(n.startswith("browser_") for n in names)
    finally:
        await s.stop()
