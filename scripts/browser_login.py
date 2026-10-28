"""Open a visible browser with a customer's profile so you can log in by hand (2FA too).
The agent then reuses that session.

    python scripts/browser_login.py +91XXXXXXXXXX https://mail.google.com

Chromium locks a profile while it's open, so if the agent is using its browser right
now, wait for it to go idle (BROWSER_IDLE_TIMEOUT) or stop the agent first.
"""
import argparse

import _bootstrap  # noqa: F401

from playwright.sync_api import sync_playwright

from app.config import load_settings
from app.customers.registry import Registry
from app.customers.store import Store


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("customer", help="phone number or customer id")
    ap.add_argument("url")
    args = ap.parse_args()

    s = load_settings()
    reg = Registry(s.data_dir)
    c = reg.by_phone(args.customer, active_only=False) or reg.get(args.customer)
    if not c:
        raise SystemExit(f"No customer {args.customer}. Add one with scripts/add_customer.py")
    profile = Store(s.data_dir).ensure_customer(c.id) / "browser_profile"

    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(str(profile), headless=False,
                                                       viewport={"width": 1280, "height": 900},
                                                       args=["--disable-blink-features=AutomationControlled"])
        except Exception as e:
            raise SystemExit(f"Could not open the profile (is the agent's browser using it?): {e}")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(args.url)
        print(f"Log in for {c.name} in the browser window, then close the window to save the session.")
        # Keep copying the cookies into this customer's own folder as they log in; their sandboxed
        # browser loads them from there (the window may close before we get a last chance).
        state = profile / "state.json"
        while True:
            try:
                ctx.storage_state(path=str(state))
                if not ctx.pages:
                    break
                ctx.pages[0].wait_for_event("close", timeout=3000)
            except Exception as e:
                if "Timeout" in type(e).__name__ or "Timeout" in str(e):
                    continue
                break
        try:
            ctx.close()
        except Exception:
            pass
    print("Saved. The agent will reuse this login.")


if __name__ == "__main__":
    main()
