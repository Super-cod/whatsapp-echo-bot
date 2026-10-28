"""Start the agent with auto-reload for development.

    python scripts/run_dev.py
"""
import _bootstrap  # noqa: F401

import uvicorn

from app.config import ROOT, load_settings

if __name__ == "__main__":
    s = load_settings()
    print(f"Local chat: http://localhost:{s.port}/chat?token=<ADMIN_TOKEN>")
    uvicorn.run("app.main:app", host=s.host, port=s.port, reload=True,
                reload_dirs=[str(ROOT / "app")])
