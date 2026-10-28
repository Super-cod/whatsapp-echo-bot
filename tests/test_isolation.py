"""Customer A must never see customer B's rows, files or browser profile."""
import pytest

from app.util import now_iso
from tests.conftest import OTHER, OWNER


async def test_customers_are_isolated(services):
    a = services.registry.by_phone(OWNER)
    b = services.registry.create_customer(OTHER, "Bob")
    ctx_a, ctx_b = services.context(a), services.context(b)

    ctx_a.db.insert("INSERT INTO messages (role, content, created_at) VALUES ('user', 'A secret', ?)", (now_iso(),))
    ctx_a.db.insert("INSERT INTO facts (key, value, updated_at) VALUES ('pin', '1234', ?)", (now_iso(),))
    (ctx_a.files_dir / "a.txt").write_text("A's file")

    # Separate database files, separate folders, separate browser profiles.
    assert ctx_a.db.path != ctx_b.db.path
    assert ctx_a.files_dir != ctx_b.files_dir
    assert ctx_a.browser_profile_dir != ctx_b.browser_profile_dir
    assert not ctx_a.browser_profile_dir.is_relative_to(ctx_b.root)

    # B's database has none of A's rows.
    assert ctx_b.db.all("SELECT * FROM messages") == []
    assert ctx_b.db.all("SELECT * FROM facts") == []

    # B can't reach A's files through its own path helper.
    assert not (ctx_b.files_dir / "a.txt").exists()
    with pytest.raises(PermissionError):
        ctx_b.safe_path(f"../../{a.id}/files/a.txt")
    with pytest.raises(PermissionError):
        ctx_b.safe_path(str(ctx_a.files_dir / "a.txt"))


async def test_customer_ids_cannot_escape_data_dir(services):
    for bad in ("../x", "..", "abc/def", "ABC123", "", "a" * 64):
        with pytest.raises(ValueError):
            services.store.get_db(bad)


async def test_migrations_create_all_tables(services):
    ctx = services.context(services.registry.by_phone(OWNER))
    names = {r["name"] for r in ctx.db.all("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in ("messages", "facts", "memory_chunks", "summaries", "tasks", "approvals",
              "reminders", "credentials", "tool_logs", "usage"):
        assert t in names
