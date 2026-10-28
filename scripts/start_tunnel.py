"""Expose localhost:PORT to the internet so Meta can reach the WhatsApp webhook.

    python scripts/start_tunnel.py

TUNNEL_PROVIDER=cloudflare (default):
  - CLOUDFLARE_TUNNEL_TOKEN set -> dashboard/API-managed tunnel (stable URL, routes set in Cloudflare)
  - CLOUDFLARE_TUNNEL_NAME set  -> `cloudflared tunnel run <name>` (locally-managed tunnel, see README)
  - neither                     -> quick tunnel with a random https://*.trycloudflare.com URL
TUNNEL_PROVIDER=ngrok          -> `ngrok http PORT` (uses NGROK_DOMAIN if set)
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import _bootstrap  # noqa: F401

from app.config import load_settings


def _find(name: str, *install_dirs: str) -> str | None:
    """Look on PATH, then in the usual install folders (a terminal opened before the
    install doesn't see the new PATH yet)."""
    found = shutil.which(name)
    if found:
        return found
    for d in install_dirs:
        p = Path(d) / f"{name}.exe"
        if p.exists():
            return str(p)
    return None


def command(s) -> list[str] | None:
    local = f"http://localhost:{s.port}"
    if s.tunnel_provider == "cloudflare":
        exe = _find("cloudflared", r"C:\Program Files (x86)\cloudflared", r"C:\Program Files\cloudflared")
        if not exe:
            sys.exit("cloudflared not found. Install: winget install --id Cloudflare.cloudflared "
                     "(Windows) or see https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/")
        if s.cloudflare_tunnel_token:
            return [exe, "tunnel", "--no-autoupdate", "run"]  # token passed via TUNNEL_TOKEN env var
        if s.cloudflare_tunnel_name:
            return [exe, "tunnel", "run", s.cloudflare_tunnel_name]
        return [exe, "tunnel", "--no-autoupdate", "--url", local]
    if s.tunnel_provider == "ngrok":
        exe = _find("ngrok", str(Path.home() / "AppData/Local/Microsoft/WinGet/Links"))
        if not exe:
            sys.exit("ngrok not found. Install it from https://ngrok.com/download and run `ngrok config add-authtoken ...`")
        cmd = [exe, "http", str(s.port), "--log", "stdout"]
        if s.ngrok_domain:
            cmd += ["--url", s.ngrok_domain]
        return cmd
    return None


def run(s):
    cmd = command(s)
    if not cmd:
        print("TUNNEL_PROVIDER=none; not starting a tunnel.")
        return
    print("Starting:", " ".join(cmd))
    env = dict(os.environ)
    if s.tunnel_provider == "cloudflare" and s.cloudflare_tunnel_token:
        env["TUNNEL_TOKEN"] = s.cloudflare_tunnel_token  # kept off the command line
        if s.public_base_url.startswith("https://"):
            print(f"\n=== Public URL: {s.public_base_url}\n=== WhatsApp webhook: {s.public_base_url}/webhook/whatsapp\n")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                            env=env, encoding="utf-8", errors="replace")
    shown = False
    for line in proc.stdout:
        sys.stdout.write(line)
        m = re.search(r"https://[a-z0-9.-]+\.(trycloudflare\.com|ngrok[a-z.-]*\.(app|io|dev))", line)
        if m and not shown:
            shown = True
            print(f"\n=== Public URL: {m.group(0)}\n=== WhatsApp webhook: {m.group(0)}/webhook/whatsapp\n")
    return proc.wait()


if __name__ == "__main__":
    sys.exit(run(load_settings()) or 0)
