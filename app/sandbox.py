"""Per-customer sandboxes: one locked-down Docker container per customer.

A customer's tools (MCP servers marked "sandbox": true) run inside their own container,
which can only see that customer's folder (mounted at /workspace). Nothing else from
this PC is mounted, the user is unprivileged, Linux capabilities are dropped, the system
files are read-only, and memory/CPU/process counts are capped. Containers start on first
use and are stopped when idle.
"""
import asyncio
import hashlib
import hmac
import logging
import shutil
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

LABEL = "personal-agent-sandbox"
BROWSER_PORT = 3000


class SandboxError(RuntimeError):
    pass


class DockerSandbox:
    def __init__(self, settings):
        self.s = settings
        self.docker = shutil.which("docker") or "docker"
        self._locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def name(customer_id: str) -> str:
        return f"agent-sbx-{customer_id}"

    @staticmethod
    def network_name(customer_id: str) -> str:
        return f"agent-net-{customer_id}"

    def browser_secret(self, customer_id: str) -> str:
        """Secret path for this customer's browser server, so no other sandbox can drive it."""
        key = (self.s.encryption_key or self.s.admin_token or "dev").encode()
        return hmac.new(key, f"browser:{customer_id}".encode(), hashlib.sha256).hexdigest()[:40]

    def run_args(self, customer_id: str, workspace: Path) -> list[str]:
        s = self.s
        offline = s.sandbox_network == "none"
        return [
            "run", "-d", "--init", "--name", self.name(customer_id),  # --init: stops cleanly, reaps zombies
            "--label", LABEL, "--label", f"{LABEL}.customer={customer_id}",
            "--user", "1000:1000",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--read-only", "--tmpfs", "/tmp:rw,size=512m", "--tmpfs", "/home/agent:rw,size=256m,uid=1000",
            "--shm-size", "512m",  # Chromium needs shared memory
            "--memory", s.sandbox_memory, "--cpus", str(s.sandbox_cpus), "--pids-limit", "512",
            # Each customer gets their own network, so sandboxes can't reach each other.
            "--network", "none" if offline else self.network_name(customer_id),
            # Break Docker Desktop's convenience names for reaching this PC.
            "--add-host", "host.docker.internal:0.0.0.0", "--add-host", "gateway.docker.internal:0.0.0.0",
            # The browser server, published only on this PC's loopback, behind a per-customer secret.
            *([] if offline else ["-p", f"127.0.0.1::{BROWSER_PORT}"]),
            "-e", f"PW_SECRET={self.browser_secret(customer_id)}",
            "-v", f"{workspace.resolve()}:/workspace:rw",
            "--workdir", "/workspace",
            s.sandbox_image,
        ]

    async def _docker(self, *args, timeout: float = 120) -> subprocess.CompletedProcess:
        def run():
            return subprocess.run([self.docker, *args], capture_output=True, text=True, timeout=timeout,
                                  encoding="utf-8", errors="replace")
        try:
            return await asyncio.to_thread(run)
        except FileNotFoundError as e:
            raise SandboxError("Docker is not installed") from e
        except subprocess.TimeoutExpired as e:
            raise SandboxError(f"docker {args[0]} timed out") from e

    async def check(self) -> str | None:
        """None if sandboxes can run, else a human-readable reason."""
        r = await self._docker("info", "--format", "{{.ServerVersion}}", timeout=20)
        if r.returncode != 0:
            return "Docker is not running (start Docker Desktop)"
        r = await self._docker("image", "inspect", self.s.sandbox_image, "--format", "{{.Id}}", timeout=20)
        if r.returncode != 0:
            return f"sandbox image {self.s.sandbox_image} not built (run: .\\agent sandbox-build)"
        return None

    async def ensure(self, customer_id: str, workspace: Path) -> str:
        """Make sure this customer's container is running; return its name."""
        lock = self._locks.setdefault(customer_id, asyncio.Lock())
        async with lock:
            name = self.name(customer_id)
            r = await self._docker("inspect", "-f", "{{.State.Running}}", name, timeout=20)
            if r.returncode == 0 and r.stdout.strip() == "true":
                return name
            if r.returncode == 0:  # exists but stopped
                r = await self._docker("start", name)
            else:
                workspace.mkdir(parents=True, exist_ok=True)
                if self.s.sandbox_network != "none":
                    net = self.network_name(customer_id)
                    if (await self._docker("network", "inspect", net, timeout=20)).returncode != 0:
                        await self._docker("network", "create", "--label", LABEL, net, timeout=30)
                r = await self._docker(*self.run_args(customer_id, workspace))
            if r.returncode != 0:
                raise SandboxError(f"could not start sandbox: {r.stderr.strip()[:300]}")
            log.info("Sandbox %s running", name)
            return name

    async def browser_endpoint(self, customer_id: str, workspace: Path) -> str:
        """Start the customer's sandbox if needed and return the address of their own browser."""
        if self.s.sandbox_network == "none":
            raise SandboxError("the browser needs SANDBOX_NETWORK=bridge")
        reason = await self.check()
        if reason:
            raise SandboxError(reason)
        name = await self.ensure(customer_id, workspace)
        r = await self._docker("port", name, str(BROWSER_PORT), timeout=20)
        hostport = next((line.strip() for line in r.stdout.splitlines() if line.startswith("127.0.0.1:")), "")
        if not hostport:
            raise SandboxError(f"browser port not published: {r.stderr.strip() or r.stdout.strip()}")
        return f"ws://{hostport}/{self.browser_secret(customer_id)}"

    def exec_command(self, container: str, command: str, args: list[str], env: dict) -> tuple[str, list[str], dict]:
        """(executable, args, extra_env) to run `command` inside the container over stdio.
        `env` is set inside the container only, never on this PC."""
        env_flags = [x for k, v in env.items() for x in ("-e", f"{k}={v}")]
        return self.docker, ["exec", "-i", *env_flags, container, command, *args], {}

    async def stop(self, customer_id: str):
        await self._docker("stop", "-t", "5", self.name(customer_id), timeout=30)

    async def stop_all(self):
        r = await self._docker("ps", "-q", "--filter", f"label={LABEL}", timeout=20)
        ids = r.stdout.split()
        if ids:
            await self._docker("stop", "-t", "5", *ids, timeout=60)

    async def remove(self, customer_id: str):
        await self._docker("rm", "-f", self.name(customer_id), timeout=30)
        await self._docker("network", "rm", self.network_name(customer_id), timeout=30)
