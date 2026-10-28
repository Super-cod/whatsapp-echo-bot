"""Production runner used by the Windows/Linux service: the agent (no auto-reload) plus
the tunnel, each restarted if it crashes.

    python scripts/run_service.py
"""
import signal
import subprocess
import sys
import threading
import time

import _bootstrap  # noqa: F401

from app.config import ROOT, load_settings

PY = sys.executable
stopping = threading.Event()


def kill_tree(proc: subprocess.Popen):
    """Stop a process and its children (the tunnel script starts cloudflared/ngrok)."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.terminate()
    try:
        proc.wait(15)
    except subprocess.TimeoutExpired:
        proc.kill()


def keep_running(name: str, cmd: list[str]):
    backoff = 2
    while not stopping.is_set():
        started = time.time()
        print(f"[service] starting {name}", flush=True)
        proc = subprocess.Popen(cmd, cwd=ROOT)
        while proc.poll() is None and not stopping.is_set():
            time.sleep(1)
        if stopping.is_set():
            kill_tree(proc)
            return
        backoff = 2 if time.time() - started > 60 else min(backoff * 2, 60)
        print(f"[service] {name} exited with {proc.returncode}; restarting in {backoff}s", flush=True)
        time.sleep(backoff)


def main():
    s = load_settings()
    threads = [threading.Thread(target=keep_running, daemon=True, args=(
        "agent", [PY, "-m", "uvicorn", "app.main:app", "--host", s.host, "--port", str(s.port)]))]
    if s.tunnel_provider in ("cloudflare", "ngrok"):
        threads.append(threading.Thread(target=keep_running, daemon=True,
                                        args=("tunnel", [PY, str(ROOT / "scripts" / "start_tunnel.py")])))
    for t in threads:
        t.start()

    def stop(*_):
        stopping.set()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        while not stopping.is_set():
            time.sleep(1)
    finally:
        stopping.set()
        for t in threads:
            t.join(20)


if __name__ == "__main__":
    main()
