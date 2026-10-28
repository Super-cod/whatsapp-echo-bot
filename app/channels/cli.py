"""Terminal chat with the running agent (uses the same local websocket as /chat).

    python -m app.channels.cli                 # chat as OWNER_PHONE
    python -m app.channels.cli --phone +9198...
"""
import argparse
import asyncio
import json
import sys

import websockets

from app.config import load_settings


async def chat(url: str):
    async with websockets.connect(url) as ws:
        print("Connected. Type a message, or 'quit'. Answer approvals with yes / no.\n")

        async def reader():
            async for raw in ws:
                e = json.loads(raw)
                if e["type"] == "text":
                    print(f"\nagent> {e['text']}\nyou> ", end="", flush=True)
                elif e["type"] == "buttons":
                    opts = " / ".join(b["title"] for b in e["buttons"])
                    print(f"\nagent> {e['text']}\n       [{opts}]  (type yes or no)\nyou> ", end="", flush=True)
                elif e["type"] == "read" and e.get("typing"):
                    print("  ✓✓ typing…", end="", flush=True)
                elif e["type"] == "reaction":
                    print(f" {e['emoji']}", end="", flush=True)
                elif e["type"] == "image":
                    print(f"\nagent> [image] {e.get('caption', '')}\nyou> ", end="", flush=True)
                elif e["type"] == "system":
                    print(f"\n[{e['text']}]\nyou> ", end="", flush=True)

        task = asyncio.create_task(reader())
        try:
            while True:
                line = await asyncio.to_thread(input, "you> ")
                if line.strip().lower() in ("quit", "exit"):
                    break
                if line.strip():
                    await ws.send(json.dumps({"type": "text", "text": line}))
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            task.cancel()


def main():
    s = load_settings()
    ap = argparse.ArgumentParser(description="Chat with the agent from the terminal")
    ap.add_argument("--phone", default=s.owner_phone, help="customer phone to chat as")
    ap.add_argument("--host", default=f"127.0.0.1:{s.port}")
    args = ap.parse_args()
    if not args.phone or not s.admin_token:
        sys.exit("Need OWNER_PHONE (or --phone) and ADMIN_TOKEN in .env. Run: python scripts/setup.py")
    from urllib.parse import quote
    url = f"ws://{args.host}/chat/ws?token={quote(s.admin_token)}&phone={quote(args.phone)}"
    try:
        asyncio.run(chat(url))
    except OSError:
        sys.exit(f"Could not connect to {args.host}. Is the agent running? (python scripts/run_dev.py)")


if __name__ == "__main__":
    main()
