"""Each user connects their own Google account from a one-time link, like "Continue with Google" on a website."""
import base64
import json
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi.testclient import TestClient

from app.core.google_auth import connection, load_credential
from app.core.security import generate_key
from app.main import build_services, create_app
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM

GOOGLE = dict(google_client_id="cid", google_client_secret="csecret", public_base_url="https://agent.example.com")
GMAIL_TASKS = " ".join(["openid", "email", "https://www.googleapis.com/auth/gmail.readonly",
                        "https://www.googleapis.com/auth/gmail.compose", "https://www.googleapis.com/auth/gmail.send",
                        "https://www.googleapis.com/auth/tasks"])


def id_token(email):
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"h.{payload}.sig"


class FakeGoogle:
    def __init__(self):
        self.requests = []

    def handler(self, req: httpx.Request):
        self.requests.append(req)
        if req.url.path.endswith("/token"):
            form = parse_qs(req.content.decode())
            assert form["code"] == ["good-code"] and form["code_verifier"][0]
            return httpx.Response(200, json={"access_token": "at", "refresh_token": "rt", "expires_in": 3600,
                                             "scope": GMAIL_TASKS, "id_token": id_token("lassi@gmail.com")})
        if req.url.path.endswith("/revoke"):
            return httpx.Response(200)
        return httpx.Response(404)


def setup(tmp_path, **kw):
    settings = make_settings(tmp_path, encryption_key=generate_key(), **{**GOOGLE, **kw})
    services = build_services(settings, llm=FakeLLM())
    fake = FakeGoogle()
    services.google_http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    return settings, services, fake


def tool_names(services, customer):
    return {t["function"]["name"] for t in services.tools.schemas(services.context(customer))}


async def link_for(services, customer, want=None):
    out = await services.tools.get("connect_account").run(services.context(customer), services=want)
    return next(w for w in out.split() if w.startswith("https://"))


def test_user_connects_their_own_google(tmp_path):
    settings, services, fake = setup(tmp_path)
    with TestClient(create_app(settings, services)) as c:
        bob = services.registry.create_customer(OTHER, "Bob")
        owner = services.registry.by_phone(OWNER)
        # Not connected: Google tools hidden, connect_account offered.
        names = tool_names(services, bob)
        assert "connect_account" in names and "gmail_search" not in names and "tasks_add" not in names

        import asyncio
        link = asyncio.run(link_for(services, bob, ["gmail", "tasks"]))
        assert link.startswith("https://agent.example.com/connect/google?link=")
        token = parse_qs(urlparse(link).query)["link"][0]

        page = c.get("/connect/google", params={"link": token}, headers={"CF-Connecting-IP": "1.2.3.4"})
        assert page.status_code == 200 and "Bob" in page.text and "Continue with Google" in page.text
        assert OTHER not in page.text  # phone is masked

        r = c.get("/connect/google/start", params=[("link", token), ("s", "gmail"), ("s", "tasks")],
                  follow_redirects=False)
        assert r.status_code == 307
        q = parse_qs(urlparse(r.headers["location"]).query)
        assert q["redirect_uri"] == ["https://agent.example.com/connect/google/callback"]
        assert "https://www.googleapis.com/auth/tasks" in q["scope"][0] and "drive" not in q["scope"][0]
        assert q["code_challenge_method"] == ["S256"] and q["access_type"] == ["offline"]

        done = c.get("/connect/google/callback", params={"state": q["state"][0], "code": "good-code"})
        assert done.status_code == 200 and "Connected" in done.text and "lassi@gmail.com" in done.text
        assert connection(services, bob.id)["services"] == ["gmail", "tasks"]
        assert load_credential(services.context(bob), "google")["refresh_token"] == "rt"
        b = services.context(bob).db.one("SELECT encrypted_blob FROM credentials")["encrypted_blob"]
        assert b"refresh_token" not in b  # stored encrypted

        # Bob's Gmail/Tasks tools appear for Bob only.
        assert {"gmail_search", "gmail_send", "tasks_add"} <= tool_names(services, bob)
        assert "drive_search" not in tool_names(services, bob) and "gmail_search" not in tool_names(services, owner)

        # The link works once.
        again = c.get("/connect/google/callback", params={"state": q["state"][0], "code": "good-code"})
        assert again.status_code == 400 and "expired" in again.text
        assert c.get("/connect/google", params={"link": token}).status_code == 400

    # Bob was told on WhatsApp (here: the local channel), and it's in his history.
    import time
    end = time.time() + 3
    while time.time() < end and not services.channels["local"].sent:
        time.sleep(0.05)
    assert any("lassi@gmail.com" in e.get("text", "") for e in services.channels["local"].sent)


def test_tampered_old_and_admin_links(tmp_path):
    import asyncio
    settings, services, _ = setup(tmp_path)
    with TestClient(create_app(settings, services)) as c:
        bob = services.registry.create_customer(OTHER, "Bob")
        owner = services.registry.by_phone(OWNER)
        first = parse_qs(urlparse(asyncio.run(link_for(services, bob))).query)["link"][0]
        second = parse_qs(urlparse(asyncio.run(link_for(services, bob))).query)["link"][0]
        assert c.get("/connect/google", params={"link": first}).status_code == 400  # replaced by the new one
        assert c.get("/connect/google", params={"link": second}).status_code == 200
        # Can't swap in another user's id.
        forged = second.replace(bob.id, owner.id, 1)
        assert c.get("/connect/google", params={"link": forged}).status_code == 400
        assert c.get("/connect/google/callback", params={"state": "x.y.1.z", "code": "good-code"}).status_code == 400
        # Admin picker: only on the PC with the admin token.
        assert c.get("/connect/google", params={"token": settings.admin_token}).status_code == 200
        assert c.get("/connect/google", params={"token": settings.admin_token},
                     headers={"CF-Connecting-IP": "1.2.3.4"}).status_code == 400
        assert c.get("/connect/google").status_code == 400


async def test_disconnect_revokes_and_hides_tools(tmp_path):
    from app.core.google_auth import save_credential
    settings, services, fake = setup(tmp_path)
    await services.start()
    try:
        owner = services.registry.by_phone(OWNER)
        ctx = services.context(owner)
        save_credential(ctx, "google", {"access_token": "at", "refresh_token": "rt", "expires_at": 0})
        services.registry.update_settings(owner.id, {"google": {"email": "me@x.com", "services": ["gmail"]}})
        assert "gmail_send" in tool_names(services, owner)
        out = await services.tools.get("disconnect_account").run(services.context(owner))
        assert out.startswith("Disconnected")
        assert any(r.url.path.endswith("/revoke") for r in fake.requests)
        assert load_credential(ctx, "google") is None and connection(services, owner.id) == {}
        assert "gmail_send" not in tool_names(services, services.registry.by_phone(OWNER))
    finally:
        await services.stop()


async def test_tasks_and_drive_tools(tmp_path):
    import time
    from app.core.google_auth import save_credential

    def handler(req: httpx.Request):
        p = req.url.path
        if p.endswith("/users/@me/lists"):
            return httpx.Response(200, json={"items": [{"id": "L1", "title": "My Tasks"}]})
        if p.endswith("/lists/L1/tasks") and req.method == "GET":
            return httpx.Response(200, json={"items": [{"id": "T1", "title": "Buy milk", "due": "2026-10-30T00:00:00Z"}]})
        if p.endswith("/lists/@default/tasks") and req.method == "POST":
            return httpx.Response(200, json={"id": "T2", "title": json.loads(req.content)["title"]})
        if p.endswith("/files/D1"):
            return httpx.Response(200, json={"id": "D1", "name": "Resume", "mimeType": "application/vnd.google-apps.document"})
        if p.endswith("/files/D1/export"):
            return httpx.Response(200, content=b"Lassi - Software Engineer")
        if p.endswith("/files/P1") and req.url.params.get("alt") == "media":
            return httpx.Response(200, content=b"%PDF ticket")
        if p.endswith("/files/P1"):
            return httpx.Response(200, json={"id": "P1", "name": "../ticket.pdf", "mimeType": "application/pdf", "size": "11"})
        return httpx.Response(404)

    settings, services, _ = setup(tmp_path)
    services.google_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await services.start()
    try:
        ctx = services.context(services.registry.by_phone(OWNER))
        save_credential(ctx, "google", {"access_token": "at", "refresh_token": "rt", "expires_at": time.time() + 3600})
        listed = await services.tools.get("tasks_list").run(ctx)
        assert "Buy milk (due 2026-10-30) id=L1/T1" in listed
        assert "Added to Google Tasks: Call mom" in await services.tools.get("tasks_add").run(ctx, title="Call mom")
        assert "Lassi - Software Engineer" in await services.tools.get("drive_read").run(ctx, file_id="D1")
        saved = await services.tools.get("drive_read").run(ctx, file_id="P1")
        assert "drive/_ticket.pdf" in saved or "drive/ticket.pdf" in saved
        assert (ctx.files_dir / "drive").is_dir() and not (ctx.files_dir / "ticket.pdf").exists()
    finally:
        await services.stop()


def test_public_pages_for_google_branding(tmp_path):
    settings, services, _ = setup(tmp_path, contact_email="me@example.com")
    with TestClient(create_app(settings, services)) as c:
        for path in ("/", "/privacy", "/terms"):
            r = c.get(path, headers={"CF-Connecting-IP": "1.2.3.4"})  # reachable through the tunnel
            assert r.status_code == 200 and "Supercod Assistant" in r.text and "me@example.com" in r.text
        assert "Limited Use" in c.get("/privacy").text
