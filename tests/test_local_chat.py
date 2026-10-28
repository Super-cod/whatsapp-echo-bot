import json

from fastapi.testclient import TestClient

from app.main import build_services, create_app
from tests.conftest import OWNER


def test_chat_requires_admin_token(settings):
    app = create_app(settings, build_services(settings))
    with TestClient(app) as client:
        assert client.get("/chat").status_code == 403
        assert client.get("/chat?token=wrong").status_code == 403
        assert client.get(f"/chat?token={settings.admin_token}").status_code == 200
        # A request that came through a tunnel is refused even with the right token.
        r = client.get(f"/chat?token={settings.admin_token}", headers={"CF-Connecting-IP": "1.2.3.4"})
        assert r.status_code == 403


def test_websocket_roundtrip(settings):
    app = create_app(settings, build_services(settings))
    with TestClient(app) as client:
        with client.websocket_connect(f"/chat/ws?token={settings.admin_token}&phone={OWNER}") as ws:
            ws.send_text(json.dumps({"type": "text", "text": "hello", "client_id": "c1"}))
            events = [json.loads(ws.receive_text()) for _ in range(5)]
    types = [e["type"] for e in events]
    assert types[0] == "ack"
    read = next(e for e in events if e["type"] == "read")
    assert read["typing"] is True and read["message_id"] == events[0]["message_id"]
    assert {"type": "reaction", "emoji": "👀"}.items() <= next(e for e in events if e["type"] == "reaction").items()
    texts = [e for e in events if e["type"] == "text"]
    assert texts and texts[0]["text"]


def test_health(settings):
    app = create_app(settings, build_services(settings))
    with TestClient(app) as client:
        h = client.get("/health").json()
    assert h["status"] == "ok" and h["llm_configured"] is False and "queue_depth" in h
