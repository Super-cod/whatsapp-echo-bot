"""MCP (Model Context Protocol) client: plug any MCP server's tools into the agent.

Servers are listed in mcp_servers.json (path: MCP_CONFIG). Each one becomes a set of
tools named "<server>__<tool>". Example entries:

    "files": {                          # runs inside each customer's own sandbox container
        "sandbox": true, "command": "mcp-server-filesystem", "args": ["/workspace"],
        "tool_risk": {"read_file": "read"}
    },
    "github": {"url": "https://api.githubcopilot.com/mcp/", "headers": {"Authorization": "Bearer ${GITHUB_TOKEN}"}}

- "sandbox": true  -> one server per customer, inside that customer's container (see app/sandbox.py),
                      seeing only their folder. Available to every customer by default.
- "url"            -> a remote server; shared, so owner-only by default.
- plain "command"  -> would run directly on this PC; refused unless ALLOW_HOST_MCP=true.
- customers: owner | all | ["+91...", ...]      risk: auto (default) | read | low | high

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
import time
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
        # Allow for starting the customer's sandbox on first use.
        self.timeout = float(cfg.get("timeout", 60)) + float(cfg.get("start_timeout", 120)) + 5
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
        # A sandboxed server runs separately for each customer, so everyone can have it;
        # a shared one could mix customers' data, so it's owner-only unless configured.
        who = self.cfg.get("customers", "all" if self.cfg.get("sandbox") else "owner")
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
        return await self.manager.call(self.server, self.remote_name, kwargs,
                                       float(self.cfg.get("timeout", 60)), ctx)


class MCPManager:
    def __init__(self, settings, config_path: Path, sandbox=None):
        self.settings = settings
        self.config_path = config_path
        self.sandbox = sandbox  # app.sandbox.DockerSandbox (or a test double)
        self.status: dict[str, str] = {}
        self._configs: dict[str, dict] = {}
        # Sessions are keyed (server, customer_id); customer_id is None for shared servers.
        self._sessions: dict[tuple, object] = {}
        self._stops: dict[tuple, asyncio.Event] = {}
        self._last_used: dict[tuple, float] = {}
        self._open_locks: dict[tuple, asyncio.Lock] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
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
            ready.set()
            loop.run_forever()
        threading.Thread(target=run, name="mcp", daemon=True).start()
        ready.wait()
        self._loop = loop
        asyncio.run_coroutine_threadsafe(self._reap_idle(), loop)

    async def _on_thread(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        except asyncio.TimeoutError:
            fut.cancel()
            raise

    # --- lifecycle --------------------------------------------------------------------------
    async def start(self, registry) -> None:
        """Discover every configured server's tools and register them. Servers that can't
        start are logged and skipped; the agent keeps working without them."""
        if self._starting is None:  # first caller starts the servers; later callers just wait
            self._starting = asyncio.ensure_future(self._start_all(registry))
        await asyncio.shield(self._starting)

    async def _start_all(self, registry):
        config = self.load_config()
        if not config:
            return
        self._configs = config
        self._ensure_loop()
        await asyncio.gather(*(self._start_one(name, cfg, registry) for name, cfg in config.items()))
        # Stop the shared discovery sandbox only once every server is done with it (stopping it
        # when the first finished killed the others still starting there).
        if self.sandbox and any(cfg.get("sandbox") for cfg in config.values()):
            try:
                await self.sandbox.stop("discovery")
            except Exception:
                pass

    async def _start_one(self, name, cfg, registry):
        self.status[name] = "starting"
        sandboxed = bool(cfg.get("sandbox"))
        if sandboxed:
            if self.sandbox is None:
                self.status[name] = "off: sandboxes are not available"
                return
            reason = await self.sandbox.check()
            if reason:
                self.status[name] = f"waiting: {reason}"
                log.warning("MCP server %s not started: %s", name, reason)
                return
        elif not cfg.get("url") and not self.settings.allow_host_mcp:
            self.status[name] = 'refused: would run directly on this PC (add "sandbox": true)'
            log.warning("MCP server %s refused: host servers are disabled (ALLOW_HOST_MCP=false)", name)
            return
        # Sandboxed servers are discovered once in a throwaway sandbox, then started per customer on demand.
        key = (name, "discovery" if sandboxed else None)
        workspace = self.settings.data_dir / "sandbox" / "discovery"
        try:
            tools = await self._on_thread(self._open(key, cfg, workspace), timeout=float(cfg.get("start_timeout", 120)))
        except Exception as e:
            self.status[name] = f"error: {type(e).__name__}: {str(e)[:200]}"
            log.error("MCP server %s failed to start: %s", name, self.status[name])
            return
        if sandboxed:
            await self._on_thread(self._close(key), timeout=30)
        added = 0
        for t in tools:
            tool = McpTool(self, name, cfg, t)
            if registry.get(tool.name):
                continue
            registry.add(tool)
            added += 1
        self.status[name] = f"ready ({added} tools{', one sandbox per user' if sandboxed else ''})"
        log.info("MCP server %s ready with %d tools", name, added)

    # --- sessions (MCP thread) ---------------------------------------------------------------------
    async def _open(self, key, cfg, workspace: Path):
        """Start the server task for `key` and wait until its tools are listed."""
        ready = asyncio.get_running_loop().create_future()
        self._stops[key] = asyncio.Event()
        self._tasks.append(asyncio.create_task(self._serve(key, cfg, ready, workspace), name=f"mcp-{key}"))
        return await ready

    async def _close(self, key):
        stop = self._stops.get(key)
        if stop:
            stop.set()
        for _ in range(50):
            if key not in self._sessions:
                return
            await asyncio.sleep(0.1)

    async def _session_for(self, key, cfg, workspace: Path):
        lock = self._open_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if key not in self._sessions:
                await self._open(key, cfg, workspace)
        self._last_used[key] = time.monotonic()
        return self._sessions[key]

    async def _serve(self, key, cfg, ready: asyncio.Future, workspace: Path):
        """One long-lived task per session: the MCP SDK needs its contexts opened and closed
        in the same task, so the connection lives here until it's stopped."""
        from mcp import ClientSession
        server, customer = key
        cfg = _expand(cfg)
        try:
            if cfg.get("url"):
                from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
                http = create_mcp_http_client(headers=cfg.get("headers") or None)
                transport = streamable_http_client(cfg["url"], http_client=http)
            else:
                from mcp.client.stdio import StdioServerParameters, stdio_client
                if cfg.get("sandbox"):
                    container = await self.sandbox.ensure(customer, workspace)
                    command, args, extra_env = self.sandbox.exec_command(
                        container, cfg["command"], cfg.get("args") or [], cfg.get("env") or {})
                    env, cwd = {**os.environ, **extra_env}, None
                else:
                    command = shutil.which(cfg["command"]) or cfg["command"]  # npx -> npx.cmd on Windows
                    args, env, cwd = cfg.get("args") or [], {**os.environ, **(cfg.get("env") or {})}, cfg.get("cwd")
                logs = self.settings.data_dir / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                errlog = open(logs / f"mcp-{server}.log", "a", encoding="utf-8")
                transport = stdio_client(StdioServerParameters(command=command, args=args, env=env, cwd=cwd),
                                         errlog=errlog)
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
                    self._sessions[key] = session
                    self._last_used[key] = time.monotonic()
                    ready.set_result(tools)
                    await self._stops[key].wait()
        except Exception as e:
            while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
                e = e.exceptions[0]  # the SDK's TaskGroup hides the real error
            if not ready.done():
                ready.set_exception(e)
            else:
                log.error("MCP session %s stopped: %s", key, e)
        finally:
            self._sessions.pop(key, None)
            self._last_used.pop(key, None)

    async def _reap_idle(self):
        """Close per-customer sessions, and stop their sandbox, after a quiet period."""
        while True:
            await asyncio.sleep(60)
            limit = self.settings.sandbox_idle_minutes * 60
            now = time.monotonic()
            idle = [k for k, t in list(self._last_used.items())
                    if k[1] not in (None, "discovery") and now - t > limit]
            for key in idle:
                await self._close(key)
            for customer in {k[1] for k in idle}:
                if self.sandbox and not any(k[1] == customer for k in self._sessions):
                    try:
                        await self.sandbox.stop(customer)
                        log.info("Stopped idle sandbox for %s", customer)
                    except Exception as e:
                        log.warning("Could not stop sandbox for %s: %s", customer, e)

    # --- calls --------------------------------------------------------------------------------------
    async def call(self, server: str, tool: str, args: dict, timeout: float, ctx=None) -> str:
        cfg = self._configs.get(server)
        if cfg is None or not self.status.get(server, "").startswith("ready"):
            return f"Error: the {server} MCP server isn't available ({self.status.get(server, 'not started')})."
        if cfg.get("sandbox"):
            if ctx is None:
                return "Error: sandboxed tools need a customer."
            key, workspace = (server, ctx.customer_id), ctx.files_dir
        else:
            key, workspace = (server, None), self.settings.data_dir / "sandbox" / "shared"

        async def go():
            session = await self._session_for(key, cfg, workspace)
            return await session.call_tool(tool, args or {}, read_timeout_seconds=timeout)
        try:
            result = await self._on_thread(go(), timeout=timeout + float(cfg.get("start_timeout", 120)))
        except asyncio.TimeoutError:
            return f"Error: {server} → {tool} timed out after {timeout:.0f}s."
        except Exception as e:
            return f"Error: {server} → {tool} failed: {type(e).__name__}: {str(e)[:300]}"
        return format_result(result)

    async def shutdown(self):
        if not self._loop:
            return

        async def stop():
            for ev in list(self._stops.values()):
                ev.set()
            if self._tasks:
                await asyncio.wait(self._tasks, timeout=10)
            if self.sandbox:
                try:
                    await self.sandbox.stop_all()
                except Exception:
                    pass
        try:
            await self._on_thread(stop(), timeout=60)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop = None
