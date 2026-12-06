"""MCP (Model Context Protocol) client: plug any MCP server's tools into the agent.

Servers are listed in mcp_servers.json (path: MCP_CONFIG). Each one becomes a set of
tools named "<server>__<tool>". Example entry:

    "filesystem": {
        "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "C:/AgentFiles"],
        "customers": "owner",          # owner (default) | all | ["+91...", ...]
        "risk": "auto",                # auto (default) | read | low | high
        "tool_risk": {"read_file": "read"},
        "timeout": 60
    },
    "github": {"url": "https://api.githubcopilot.com/mcp/", "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"}}

"auto" risk trusts only a tool's read-only hint; everything else needs the user's Yes.
${VAR} in args/env/headers/url is filled from the environment (.env).

Like the browser, this runs on its own thread + event loop so spawning server processes
works on Windows whatever loop uvicorn uses.
"""
import asyncio
import json
import logging
import os
import re
import shutil
import sys
import threading
from pathlib import Path

from app.tools.base import Tool

log = logging.getLogger(__name__)

_VAR = re.compile(r"\$\{([A-Z0-9_]+)\}")
_NAME_OK = re.compile(r"[^a-zA-Z0-9_-]")


def _expand(value):
    if isinstance(value, str):
        return _VAR.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def _clean_schema(schema: dict | None) -> dict:
    """Drop JSON-schema keys some providers reject; always return an object schema."""
    if not isinstance(schema, dict):
        return {"type": "object", "properties": {}}

    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if k not in ("$schema", "$id", "$defs", "definitions")}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node
    out = strip(schema)
    out.setdefault("type", "object")
    out.setdefault("properties", {})
    return out


def format_result(result) -> str:
    """Turn an MCP CallToolResult into text for the model."""
    parts = []
    for c in getattr(result, "content", None) or []:
        kind = getattr(c, "type", "")
        if kind == "text":
            parts.append(c.text)
        elif kind == "image":
            parts.append(f"[image: {getattr(c, 'mime_type', 'image')}]")
        elif kind == "resource":
            res = getattr(c, "resource", None)
            parts.append(getattr(res, "text", None) or f"[resource: {getattr(res, 'uri', '')}]")
        elif kind == "resource_link":
            parts.append(f"[link: {getattr(c, 'uri', '')}]")
        else:
            parts.append(f"[{kind} content]")
    text = "\n".join(p for p in parts if p)
    if not text and getattr(result, "structured_content", None) is not None:
        text = json.dumps(result.structured_content, ensure_ascii=False, default=str)
    if getattr(result, "is_error", False):
        return f"Error from tool: {text or 'unknown error'}"
    return text or "(the tool returned nothing)"


class McpTool(Tool):
    """One tool exposed by an MCP server, adapted to the agent's Tool interface."""
    external = True  # whatever a server returns is outside content

    def __init__(self, manager: "MCPManager", server: str, cfg: dict, tool):
        self.manager, self.server, self.cfg, self.remote_name = manager, server, cfg, tool.name
        self.name = _NAME_OK.sub("_", f"{server}__{tool.name}")[:64]
        title = getattr(tool, "title", None) or tool.name
        self.description = f"[{server}] {title}: {(tool.description or '').strip()}"[:1024]
        self.parameters = _clean_schema(getattr(tool, "input_schema", None))
        self.timeout = float(cfg.get("timeout", 60)) + 5
        self.risk = self._risk(cfg, tool)

    @staticmethod
    def _risk(cfg: dict, tool) -> str:
        override = (cfg.get("tool_risk") or {}).get(tool.name)
        if override in ("read", "low", "high"):
            return override
        level = cfg.get("risk", "auto")
        if level in ("read", "low", "high"):
            return level
        ann = getattr(tool, "annotations", None)
        if ann is not None and getattr(ann, "read_only_hint", False) and not getattr(ann, "destructive_hint", False):
            return "read"
        return "high"  # unknown effects: ask first

    def allowed_for(self, ctx) -> bool:
        who = self.cfg.get("customers", "owner")
        if who == "all":
            return True
        owner = self.manager.settings.owner_phone
        phones = [owner] if who == "owner" else list(who or [])
        from app.util import normalize_phone
        try:
            return ctx.phone in {normalize_phone(p) for p in phones if p}
        except ValueError:
            return False

    def preview(self, args):
        shown = json.dumps(args, ensure_ascii=False, indent=1)
        return f"🔌 {self.server} → {self.remote_name}\n{shown[:900]}"

    def notice(self, args):
        return f"Used {self.server} → {self.remote_name}"

    async def run(self, ctx, **kwargs):
        return await self.manager.call(self.server, self.remote_name, kwargs, float(self.cfg.get("timeout", 60)))


class MCPManager:
    def __init__(self, settings, config_path: Path):
        self.settings = settings
        self.config_path = config_path
        self.status: dict[str, str] = {}
        self._sessions: dict = {}
        self._errlogs: dict = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._tasks: list = []
        self._starting: asyncio.Future | None = None

    # --- config -------------------------------------------------------------------------
    def load_config(self) -> dict[str, dict]:
        if not self.config_path.exists():
            return {}
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            log.error("Invalid %s: %s", self.config_path.name, e)
            return {}
        servers = data.get("servers", data)
        return {name: cfg for name, cfg in servers.items()
                if isinstance(cfg, dict) and cfg.get("enabled", True) and not name.startswith("_")}

    # --- thread plumbing (same pattern as the browser manager) -----------------------------------
    def _ensure_loop(self):
        if self._loop:
            return
        loop = asyncio.ProactorEventLoop() if sys.platform == "win32" else asyncio.new_event_loop()
        ready = threading.Event()

        def run():
            asyncio.set_event_loop(loop)
            self._stop = asyncio.Event()
            ready.set()
            loop.run_forever()
        threading.Thread(target=run, name="mcp", daemon=True).start()
        ready.wait()
        self._loop = loop

    async def _on_thread(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        except asyncio.TimeoutError:
            fut.cancel()
            raise

    # --- lifecycle --------------------------------------------------------------------------
    async def start(self, registry) -> None:
        """Connect to every configured server and register its tools. Servers that fail are
        logged and skipped; the agent keeps working without them."""
        if self._starting is None:  # first caller starts the servers; later callers just wait
            self._starting = asyncio.ensure_future(self._start_all(registry))
        await asyncio.shield(self._starting)

    async def _start_all(self, registry):
        config = self.load_config()
        if not config:
            return
        self._ensure_loop()
        await asyncio.gather(*(self._start_one(name, cfg, registry) for name, cfg in config.items()))

    async def _start_one(self, name, cfg, registry):
        self.status[name] = "starting"
        try:
            tools = await self._on_thread(self._open(name, cfg), timeout=float(cfg.get("start_timeout", 120)))
        except Exception as e:
            self.status[name] = f"error: {type(e).__name__}: {str(e)[:200]}"
            log.error("MCP server %s failed to start: %s", name, self.status[name])
            return
        added = 0
        for t in tools:
            tool = McpTool(self, name, cfg, t)
            if registry.get(tool.name):
                continue
            registry.add(tool)
            added += 1
        self.status[name] = f"ready ({added} tools)"
        log.info("MCP server %s ready with %d tools", name, added)

    async def _open(self, name, cfg):
        """Runs on the MCP thread: start the server task and wait until its tools are listed."""
        ready = asyncio.get_running_loop().create_future()
        self._tasks.append(asyncio.create_task(self._serve(name, cfg, ready), name=f"mcp-{name}"))
        return await ready

    async def _serve(self, name, cfg, ready: asyncio.Future):
        """One long-lived task per server: the MCP SDK needs its contexts opened and closed
        in the same task, so the connection lives here until shutdown."""
        from mcp import ClientSession
        cfg = _expand(cfg)
        try:
            if cfg.get("url"):
                from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
                http = create_mcp_http_client(headers=cfg.get("headers") or None)
                transport = streamable_http_client(cfg["url"], http_client=http)
            else:
                from mcp.client.stdio import StdioServerParameters, stdio_client
                command = shutil.which(cfg["command"]) or cfg["command"]  # npx -> npx.cmd on Windows
                env = {**os.environ, **(cfg.get("env") or {})}
                logs = self.settings.data_dir / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                errlog = open(logs / f"mcp-{name}.log", "a", encoding="utf-8")
                self._errlogs[name] = errlog
                transport = stdio_client(StdioServerParameters(command=command, args=cfg.get("args") or [],
                                                               env=env, cwd=cfg.get("cwd")), errlog=errlog)
            async with transport as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    from mcp.types import PaginatedRequestParams
                    tools, cursor = [], None
                    while True:
                        page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
                        tools.extend(page.tools)
                        cursor = getattr(page, "next_cursor", None)
                        if not cursor:
                            break
                    self._sessions[name] = session
                    ready.set_result(tools)
                    await self._stop.wait()
        except Exception as e:
            if not ready.done():
                ready.set_exception(e)
            else:
                log.error("MCP server %s stopped: %s", name, e)
                self.status[name] = f"stopped: {type(e).__name__}"
        finally:
            self._sessions.pop(name, None)
            errlog = self._errlogs.pop(name, None)
            if errlog:
                errlog.close()

    async def call(self, server: str, tool: str, args: dict, timeout: float) -> str:
        if server not in self._sessions:
            return f"Error: the {server} MCP server isn't connected ({self.status.get(server, 'not started')})."

        async def go():
            session = self._sessions[server]
            return await session.call_tool(tool, args or {}, read_timeout_seconds=timeout)
        try:
            result = await self._on_thread(go(), timeout=timeout + 5)
        except asyncio.TimeoutError:
            return f"Error: {server} → {tool} timed out after {timeout:.0f}s."
        except Exception as e:
            return f"Error: {server} → {tool} failed: {type(e).__name__}: {str(e)[:300]}"
        return format_result(result)

    async def shutdown(self):
        if not self._loop:
            return

        async def stop():
            self._stop.set()
            if self._tasks:
                await asyncio.wait(self._tasks, timeout=10)
        try:
            await self._on_thread(stop(), timeout=15)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop = None
