"""One-time setup: create .env from .env.example, generate ENCRYPTION_KEY and ADMIN_TOKEN
if missing, rename old WhatsApp variable names, and create the owner customer.

    python scripts/setup.py
"""
import re
import secrets

import _bootstrap  # noqa: F401

from app.config import ROOT, load_settings
from app.core.security import generate_key

ENV = ROOT / ".env"
EXAMPLE = ROOT / ".env.example"
RENAMES = {"PHONE_NUMBER_ID": "WHATSAPP_PHONE_NUMBER_ID", "VERIFY_TOKEN": "WHATSAPP_VERIFY_TOKEN",
           "APP_SECRET": "WHATSAPP_APP_SECRET"}


def read_env() -> list[str]:
    if ENV.exists():
        return ENV.read_text(encoding="utf-8").splitlines()
    return EXAMPLE.read_text(encoding="utf-8").splitlines() if EXAMPLE.exists() else []


def get(lines, key):
    for ln in lines:
        m = re.match(rf"^{key}=(.*)$", ln)
        if m:
            return m.group(1).strip()
    return None


def set_(lines, key, value):
    for i, ln in enumerate(lines):
        if ln.startswith(f"{key}="):
            lines[i] = f"{key}={value}"
            return
    lines.append(f"{key}={value}")


def main():
    lines = read_env()
    for old, new in RENAMES.items():
        old_val = get(lines, old)
        if old_val is not None:
            lines = [ln for ln in lines if not ln.startswith(f"{old}=")]
            if not get(lines, new):
                set_(lines, new, old_val)
            print(f"Renamed {old} -> {new}")
    if not get(lines, "ENCRYPTION_KEY"):
        set_(lines, "ENCRYPTION_KEY", generate_key())
        print("Generated ENCRYPTION_KEY (back it up: without it stored logins can't be decrypted)")
    if not get(lines, "ADMIN_TOKEN"):
        set_(lines, "ADMIN_TOKEN", secrets.token_urlsafe(24))
        print("Generated ADMIN_TOKEN")
    if not get(lines, "WHATSAPP_VERIFY_TOKEN"):
        set_(lines, "WHATSAPP_VERIFY_TOKEN", secrets.token_urlsafe(32))
        print("Generated WHATSAPP_VERIFY_TOKEN")
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")

    s = load_settings(ENV)
    if s.owner_phone:
        from app.customers.registry import Registry
        from app.customers.store import Store
        reg = Registry(s.data_dir)
        c = reg.create_customer(s.owner_phone, s.owner_name)
        Store(s.data_dir).ensure_customer(c.id)
        print(f"Owner customer ready: {c.name} {c.phone_e164} (id {c.id})")
    else:
        print("Set OWNER_PHONE in .env, then run this again to create your customer.")
    print(f"\nLocal chat: http://localhost:{s.port}/chat?token=<ADMIN_TOKEN from .env>")


if __name__ == "__main__":
    main()
