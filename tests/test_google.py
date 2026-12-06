"""Gmail/Calendar tools with a mocked Google API: risk levels, encryption, hiding when unconfigured."""
import base64
import json
import time

import httpx

from app.core.google_auth import load_credential, save_credential
from app.core.security import generate_key
from app.main import build_services
from app.tools.registry import discover
from tests.conftest import OTHER, OWNER, make_settings

GOOGLE = dict(google_client_id="cid", google_client_secret="csecret")


class FakeGoogle:
    def __init__(self):
        self.requests: list[httpx.Request] = []

    def handler(self, req: httpx.Request):
        self.requests.append(req)
        p = req.url.path
        if p.endswith("/token"):
            return httpx.Response(200, json={"access_token": "fresh", "expires_in": 3600})
        if p.endswith("/messages/send"):
            return httpx.Response(200, json={"id": "sent1"})
        if p.endswith("/messages") and req.method == "GET":
            return httpx.Response(200, json={"messages": [{"id": "m1"}]})
        if "/messages/m1" in p:
            body = base64.urlsafe_b64encode(b"Your OTP is 1234").decode()
            return httpx.Response(200, json={"snippet": "Your OTP", "payload": {
                "mimeType": "text/plain", "body": {"data": body},
                "headers": [{"name": "From", "value": "bank@x.com"}, {"name": "Subject", "value": "OTP"}]}})
        if "/events" in p:
            return httpx.Response(200, json={"items": [], "id": "e1", "summary": "Dentist"})
        return httpx.Response(404)


async def make(tmp_path, **kw):
    s = build_services(make_settings(tmp_path, encryption_key=generate_key(), **kw))
    fake = FakeGoogle()
    s.google_http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    await s.start()
    return s, fake


async def test_google_tools_hidden_when_not_configured(tmp_path):
    s, _ = await make(tmp_path)
    try:
        names = {t["function"]["name"] for t in s.tools.schemas()}
        assert "gmail_send" not in names and "calendar_list" not in names
        assert "web_search" in names
    finally:
        await s.stop()


async def test_risk_levels(tmp_path):
    tools = {t.name: t for t in discover()}
    assert tools["gmail_search"].risk == "read" and tools["gmail_read"].risk == "read"
    assert tools["gmail_draft"].risk == "low" and tools["gmail_send"].risk == "high"
    assert tools["calendar_list"].risk == "read"
    assert tools["calendar_create"].risk == "low" and tools["calendar_update"].risk == "low"
    assert tools["calendar_delete"].risk == "high"
    # Inviting people sends them messages -> high.
    assert await tools["calendar_create"].risk_for(None, {"summary": "x", "attendees": ["a@b.c"]}) == "high"


async def test_credentials_encrypted_and_per_customer(tmp_path):
    s, _ = await make(tmp_path, **GOOGLE)
    try:
        a = s.context(s.registry.by_phone(OWNER))
        b = s.context(s.registry.create_customer(OTHER, "Bob"))
        save_credential(a, "google", {"access_token": "secret-token", "refresh_token": "r", "expires_at": 0})
        raw = a.db.one("SELECT encrypted_blob FROM credentials")["encrypted_blob"]
        assert b"secret-token" not in raw
        assert load_credential(a, "google")["access_token"] == "secret-token"
        assert load_credential(b, "google") is None
    finally:
        await s.stop()


async def test_gmail_flow_with_refresh(tmp_path):
    s, fake = await make(tmp_path, **GOOGLE)
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        save_credential(ctx, "google", {"access_token": "old", "refresh_token": "r", "expires_at": time.time() - 10})
        out = await s.tools.get("gmail_search").run(ctx, query="otp")
        assert "bank@x.com" in out and "OTP" in out
        assert any(r.url.path.endswith("/token") for r in fake.requests)  # expired -> refreshed
        assert load_credential(ctx, "google")["access_token"] == "fresh"
        assert "Your OTP is 1234" in await s.tools.get("gmail_read").run(ctx, message_id="m1")

        await s.tools.get("gmail_send").run(ctx, to="a@b.com", subject="Hi", body="Hello")
        sent = [r for r in fake.requests if r.url.path.endswith("/messages/send")][0]
        raw = base64.urlsafe_b64decode(json.loads(sent.content)["raw"]).decode()
        assert "To: a@b.com" in raw and "Subject: Hi" in raw
    finally:
        await s.stop()


async def test_not_connected_message(tmp_path):
    s, _ = await make(tmp_path, **GOOGLE)
    try:
        ctx = s.context(s.registry.by_phone(OWNER))
        out = await s.tools.get("calendar_list").run(ctx)
        assert out.startswith("Error: Google isn't connected") and "/connect/google" in out
    finally:
        await s.stop()


def test_all_day_event_defaults_end_to_next_day():
    from app.tools.calendar_google import _event_body
    body = _event_body("Asia/Kolkata", summary="Holiday", start="2026-12-25")
    assert body["start"] == {"date": "2026-12-25"}
    assert body["end"] == {"date": "2026-12-26"}


def test_timed_event_defaults_end_to_one_hour():
    from app.tools.calendar_google import _event_body
    body = _event_body("Asia/Kolkata", summary="Call", start="2026-12-25T15:00")
    assert body["start"]["dateTime"] == "2026-12-25T15:00"
    assert body["end"]["dateTime"] == "2026-12-25T16:00"
