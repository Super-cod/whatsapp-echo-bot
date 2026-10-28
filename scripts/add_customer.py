"""Add (or re-activate) a customer and create their folders and database.

    python scripts/add_customer.py +91XXXXXXXXXX "Swayam"
    python scripts/add_customer.py +91XXXXXXXXXX --block
"""
import argparse

import _bootstrap  # noqa: F401

from app.config import load_settings
from app.customers.registry import Registry
from app.customers.store import Store


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("phone")
    ap.add_argument("name", nargs="?", default="Customer")
    ap.add_argument("--block", action="store_true", help="block this number instead")
    args = ap.parse_args()

    s = load_settings()
    reg, store = Registry(s.data_dir), Store(s.data_dir)
    c = reg.by_phone(args.phone, active_only=False) or reg.create_customer(args.phone, args.name)
    reg.set_status(c.id, "blocked" if args.block else "active")
    root = store.ensure_customer(c.id)
    print(f"{'Blocked' if args.block else 'Active'}: {c.name} {c.phone_e164}\n  id: {c.id}\n  data: {root}")


if __name__ == "__main__":
    main()
