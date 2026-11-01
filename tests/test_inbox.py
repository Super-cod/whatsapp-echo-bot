"""/inbox: read-only WhatsApp Web-style view of every user's conversation."""
import json

from fastapi.testclient import TestClient

from app.main import build_services, create_app
from app.util import now_iso
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM


def setup(tmp_path):
    settings = make_settings(tmp_path)
    services = build_services(settings, llm=FakeLLM())
    return settings, services


def test_inbox_lists_chats_and_messages(tmp_path):
    settings, services = setup(tmp_path)
    with TestClient(create_app(settings, services)) as c:
        tok = {"token": settings.admin_token}
        assert c.get("/inbox").status_code == 403
        assert c.get("/inbox", params=tok).status_code == 200
        assert c.get("/inbox", params=tok, headers={"CF-Connecting-IP": "1.2.3.4"}).status_code == 403  # not via tunnel

        bob = services.registry.create_customer(OTHER, "Bob")
        services.registry.update_settings(bob.id, {"profile": {"city": "Pune"}})
        db = services.store.get_db(bob.id)
        ctx = services.context(bob)
        (ctx.files_dir / "inbox").mkdir(parents=True)
        (ctx.files_dir / "inbox" / "2026-10-29_ticket.pdf").write_bytes(b"%PDF ticket")
        db.insert("INSERT INTO messages (role, content, media_json, created_at) VALUES ('user', '[file: 2026-10-29_ticket.pdf]', ?, ?)",
                  (json.dumps([{"type": "document", "path": "inbox/2026-10-29_ticket.pdf", "size": 11}]), now_iso()))
        db.insert("INSERT INTO messages (role, content, created_at) VALUES ('assistant', 'Got your ticket ✈️', ?)", (now_iso(),))

        chats = c.get("/inbox/api/chats", params=tok).json()["chats"]
        assert {x["phone"] for x in chats} == {OWNER, OTHER}
        bob_chat = next(x for x in chats if x["phone"] == OTHER)
        assert bob_chat["name"] == "Bob" and bob_chat["last_text"] == "Got your ticket ✈️" and bob_chat["city"] == "Pune"
        assert bob_chat["last_role"] == "assistant" and bob_chat["count"] == 2

        msgs = c.get("/inbox/api/messages", params={**tok, "phone": OTHER}).json()["messages"]
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        assert msgs[0]["files"] == [{"path": "inbox/2026-10-29_ticket.pdf", "type": "document", "size": 11,
                                     "name": "2026-10-29_ticket.pdf"}]
        # Only newer messages when polling.
        assert c.get("/inbox/api/messages", params={**tok, "phone": OTHER, "after_id": msgs[-1]["id"]}).json()["messages"] == []

        f = c.get("/inbox/api/file", params={**tok, "phone": OTHER, "path": "inbox/2026-10-29_ticket.pdf"})
        assert f.status_code == 200 and f.content == b"%PDF ticket"
        # Can't use one user's chat to read another user's (or any other) file.
        owner = services.registry.by_phone(OWNER)
        sneaky = f"../../{owner.id}/agent.db"
        assert c.get("/inbox/api/file", params={**tok, "phone": OTHER, "path": sneaky}).status_code == 403
