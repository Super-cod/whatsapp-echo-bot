r"""One command for everything: the agent, the public tunnel and your MCP servers.

    .\agent              run in this window (Ctrl+C stops everything)
    .\agent bg           run in the background (you can close the window)
    .\agent stop         stop everything
    .\agent restart      stop, then start in the background (use after changing code or .env)
    .\agent status       is it running? shows your links
    .\agent sandbox-build   build the per-user sandbox image (once; needs Docker Desktop running)
    .\agent sandboxes       list users' sandbox containers

(agent.bat on Windows, ./agent.sh on Linux/macOS; both just run `python agent.py ...`.)
Crashed parts restart by themselves. To also start at boot, install the service (README section 6).
"""
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VENV_PY = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
LOG = ROOT / "data" / "logs" / "service.log"

# Always run inside the project's virtualenv.
if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
    sys.exit(subprocess.call([str(VENV_PY), __file__, *sys.argv[1:]]))

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))


def settings():
    from app.config import load_settings
    return load_settings()


def health(port: int) -> dict | None:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=3) as r:
            return json.load(r)
    except Exception:
        return None


def our_processes(port: int) -> list[tuple[int, str]]:
    """PIDs of everything this project started: runner, agent, tunnel script, cloudflared/ngrok."""
    markers = ["scripts/run_service.py", "scripts\\run_service.py", "uvicorn app.main:app",
               "start_tunnel.py", "tunnel --no-autoupdate run", f"localhost:{port}", f"http {port}"]
    import re
    # `.\agent` left running in another window: `python agent.py` with no command, or run/start/fg.
    foreground = re.compile(r"agent\.py\"?\s*(run|start|fg)?\s*$", re.IGNORECASE)
    me = os.getpid()
    rows = []
    if sys.platform == "win32":
        ps = ("Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | "
              "ForEach-Object { \"$($_.ProcessId)`t$($_.ParentProcessId)`t$($_.Name)`t$($_.CommandLine)\" }")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                             encoding="utf-8", errors="replace").stdout
        procs = {}
        for line in out.splitlines():
            pid, ppid, name, cmd = (line.split("\t", 3) + ["", "", ""])[:4]
            if pid.isdigit():
                procs[int(pid)] = (int(ppid) if ppid.isdigit() else 0, name.lower(), cmd)
        mine, p = set(), me  # this command and the launcher(s) that started it
        while p in procs and p not in mine:
            mine.add(p)
            p = procs[p][0]
        root = str(ROOT).lower()

        def ours(pid, cmd):  # this project's agent.py, even when started as a bare `python agent.py`
            return root in cmd.lower() or any(pp == pid and root in c.lower() for pp, _, c in procs.values())

        for pid, (_, name, cmd) in procs.items():
            if pid in mine or name not in ("python.exe", "pythonw.exe", "cloudflared.exe", "ngrok.exe"):
                continue
            if any(m in cmd for m in markers) or (foreground.search(cmd.strip()) and ours(pid, cmd)):
                rows.append((pid, cmd))
    else:
        out = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True).stdout
        for line in out.splitlines():
            pid, _, cmd = line.strip().partition(" ")
            if pid.isdigit() and int(pid) != me and any(m in cmd for m in markers) and "agent.py" not in cmd:
                rows.append((int(pid), cmd))
    return rows


def stop(s) -> int:
    procs = []
    for _ in range(3):  # again, in case a runner restarted its agent while we were stopping it
        found = our_processes(s.port)
        if not found:
            break
        procs += found
        for pid, _ in found:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)
            else:
                subprocess.run(["kill", str(pid)], capture_output=True)
        time.sleep(1)
    for _ in range(20):
        if health(s.port) is None:
            break
        time.sleep(0.5)
    # Per-user sandbox containers (the agent is force-stopped, so it can't stop them itself).
    try:
        ids = subprocess.run(["docker", "ps", "-q", "--filter", "label=personal-agent-sandbox"],
                             capture_output=True, text=True, timeout=20).stdout.split()
        if ids:
            subprocess.run(["docker", "stop", "-t", "5", *ids], capture_output=True, timeout=60)
            print(f"Stopped {len(ids)} user sandbox(es).")
    except (OSError, subprocess.SubprocessError):
        pass  # Docker not installed or not running: nothing to stop
    print(f"Stopped ({len(procs)} process(es))." if procs else "Nothing was running.")
    return 0


def links(s, h: dict | None):
    from urllib.parse import quote
    base = f"http://localhost:{s.port}"
    print("\n  ✅ Agent is running" if h else "\n  ❌ Agent is not running")
    if not h:
        return
    print(f"     LLM: {'ready' if h.get('llm_configured') else 'NOT configured (.env)'}   "
          f"WhatsApp: {'ready' if h.get('whatsapp_configured') else 'NOT configured (.env)'}")
    for name, state in (h.get("mcp_servers") or {}).items():
        print(f"     MCP {name}: {state}")
    print(f"\n  Inbox (all chats): {base}/inbox?token={s.admin_token}")
    print(f"  Chat here:     {base}/chat?token={s.admin_token}")
    print(f"  History:       {base}/admin/history?phone={quote(s.owner_phone)}&token={s.admin_token}")
    print(f"  Status:        {base}/admin/status?token={s.admin_token}")
    if s.public_base_url.startswith("https://"):
        print(f"  Public URL:    {s.public_base_url}")
        print(f"  WhatsApp hook: {s.public_base_url}/webhook/whatsapp")
    print()


def wait_up(s, seconds=90) -> dict | None:
    end = time.time() + seconds
    while time.time() < end:
        h = health(s.port)
        if h:
            time.sleep(3)  # give MCP servers a moment to report in
            return health(s.port) or h
        time.sleep(1)
    return None


def preflight(s) -> bool:
    if not (ROOT / ".env").exists():
        print("No .env yet, running first-time setup…")
        subprocess.call([sys.executable, str(ROOT / "scripts" / "setup.py")])
        return False
    if health(s.port):
        print("Already running. (Use `.\\agent restart` to restart it.)")
        links(s, health(s.port))
        return False
    return True


def start_foreground(s):
    if not preflight(s):
        return 0
    import threading
    import run_service

    def announce():
        links(s, wait_up(s))
        print("  Press Ctrl+C to stop everything.\n")
    threading.Thread(target=announce, daemon=True).start()
    run_service.main()
    return 0


def start_background(s):
    if not preflight(s):
        return 0
    LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "a", encoding="utf-8")
    kw = {"stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL, "cwd": ROOT}
    if sys.platform == "win32":
        kw["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    subprocess.Popen([sys.executable, str(ROOT / "scripts" / "run_service.py")], **kw)
    print("Starting in the background…")
    h = wait_up(s)
    links(s, h)
    print(f"  Logs: {LOG}\n  Stop with: .\\agent stop\n" if h else f"  It didn't come up; check {LOG}\n")
    return 0 if h else 1


def main():
    cmd = (sys.argv[1] if len(sys.argv) > 1 else "run").lower()
    s = settings()
    if cmd in ("run", "start", "fg"):
        return start_foreground(s)
    if cmd in ("bg", "background"):
        return start_background(s)
    if cmd == "stop":
        return stop(s)
    if cmd == "restart":
        stop(s)
        return start_background(s)
    if cmd == "status":
        links(s, health(s.port))
        return 0
    if cmd == "sandbox-build":
        print(f"Building the per-user sandbox image {s.sandbox_image} (first time takes a few minutes)…")
        code = subprocess.call(["docker", "build", "-t", s.sandbox_image, str(ROOT / "sandbox")])
        print("Done. Now run: .\\agent restart" if code == 0 else "Build failed (is Docker Desktop running?)")
        return code
    if cmd == "sandboxes":
        return subprocess.call(["docker", "ps", "-a", "--filter", "label=personal-agent-sandbox",
                                "--format", "table {{.Names}}\t{{.Status}}\t{{.RunningFor}}"])
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
