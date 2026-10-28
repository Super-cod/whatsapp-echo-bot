"""Store a website login (encrypted) so the agent can fill it with browser_fill_login.
The password never goes to the AI model.

    python scripts/save_login.py +91XXXXXXXXXX example.com
"""
import argparse
import getpass
import json

import _bootstrap  # noqa: F401

from app.config import load_settings
from app.core.security import Crypto
from app.customers.registry import Registry
from app.customers.store import Store
from app.util import now_iso


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("customer", help="phone number or customer id")
    ap.add_argument("domain", help="e.g. example.com (subdomains match too)")
    args = ap.parse_args()

    s = load_settings()
    reg = Registry(s.data_dir)
    c = reg.by_phone(args.customer, active_only=False) or reg.get(args.customer)
    if not c:
        raise SystemExit(f"No customer {args.customer}")
    username = input("Username / email: ").strip()
    password = getpass.getpass("Password (hidden): ")
    blob = Crypto(s.encryption_key).encrypt(json.dumps({"username": username, "password": password}))
    db = Store(s.data_dir).get_db(c.id)
    domain = args.domain.lower().removeprefix("www.")
    db.execute("INSERT INTO credentials (service, encrypted_blob, updated_at) VALUES (?, ?, ?) "
               "ON CONFLICT(service) DO UPDATE SET encrypted_blob = excluded.encrypted_blob, updated_at = excluded.updated_at",
               (f"login:{domain}", blob, now_iso()))
    print(f"Saved login for {domain} (encrypted).")


if __name__ == "__main__":
    main()
