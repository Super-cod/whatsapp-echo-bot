"""WhatsApp adapter against a mocked Graph API."""
import hashlib
import hmac
import json
import time
from datetime import timedelta

import httpx
from fastapi.testclient import TestClient

from app.channels.whatsapp import WhatsAppChannel
from app.main import build_services, create_app
from app.util import utcnow
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, text

WA = dict(whatsapp_token="EAAtesttoken", whatsapp_phone_number_id="123", whatsapp_verify_token="vt",
          whatsapp_app_secret="shh")


class Graph:
    """Records what we send to graph.facebook.com."""

    def __init__(self):
        self.sent: list[dict] = []

    def handler(self, request: httpx.Request):
        if request.url.path.endswith("/messages"):
            self.sent.append(json.loads(request.content))
            return httpx.Response(200, json={"messages": [{"id": "wamid.out"}]})
        if "lookaside" in str(request.url):
            return httpx.Response(200, content=b"OggS fake audio")
        if request.url.path.endswith("/media-1"):
            return httpx.Response(200, json={"url": "https://lookaside.example/media-1", "mime_type": "audio/ogg"})
        return httpx.Response(404)

    def of_type(self, t):
        return [x for x in self.sent if x.get("type") == t]


def make(tmp_path, llm, **kw):
    settings = make_settings(tmp_path, **WA, **kw)
    services = build_services(settings, llm=llm)
    graph = Graph()
    services.channels["whatsapp"] = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(graph.handler)))
    return settings, services, graph


def webhook_body(mid="wamid.in1", body="hello", sender=OWNER.lstrip("+"), kind="text", extra=None):
    m = {"from": sender, "id": mid, "timestamp": "1", "type": kind}
    m.update(extra or {"text": {"body": body}})
    return json.dumps({"object": "whatsapp_business_account", "entry": [{"changes": [{"value": {"messages": [m]}}]}]}).encode()


def sign(body: bytes, secret="shh"):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def wait_for(cond, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_verify_handshake(tmp_path):
    settings, services, _ = make(tmp_path, FakeLLM())
    with TestClient(create_app(settings, services)) as c:
        ok = c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "vt", "hub.challenge": "42"})
        bad = c.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "no", "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    assert bad.status_code == 403


def test_signature_required(tmp_path):
    settings, services, graph = make(tmp_path, FakeLLM())
    body = webhook_body()
    with TestClient(create_app(settings, services)) as c:
        assert c.post("/webhook/whatsapp", content=body).status_code == 403
        assert c.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body, "wrong")}).status_code == 403
    assert graph.sent == []


def test_message_flow_reactions_and_dedupe(tmp_path):
    settings, services, graph = make(tmp_path, FakeLLM(lambda m, t: text("Hi there!")))
    body = webhook_body()
    with TestClient(create_app(settings, services)) as c:
        for _ in range(2):  # Meta retries: the second delivery must be ignored
            r = c.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)})
            assert r.status_code == 200
        assert wait_for(lambda: len(graph.of_type("reaction")) >= 2)
    texts = [x["text"]["body"] for x in graph.of_type("text")]
    assert texts == ["Hi there!"]
    assert [x["reaction"]["emoji"] for x in graph.of_type("reaction")] == ["👀", "✅"]
    assert graph.of_type("text")[0]["to"] == OWNER.lstrip("+")
    assert len([x for x in graph.sent if x.get("status") == "read"]) == 1  # duplicate not re-read


def test_default_is_blue_ticks_and_typing_without_reactions(tmp_path):
    llm = FakeLLM(lambda m, t: text("Hey!"))
    settings = make_settings(tmp_path, **WA, reactions="off")
    services = build_services(settings, llm=llm)
    graph = Graph()
    services.channels["whatsapp"] = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(graph.handler)))
    body = webhook_body()
    with TestClient(create_app(settings, services)) as c:
        c.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)})
        assert wait_for(lambda: graph.of_type("text"))
    read = [x for x in graph.sent if x.get("status") == "read"]
    assert read and read[0] == {"messaging_product": "whatsapp", "status": "read", "message_id": "wamid.in1",
                                "typing_indicator": {"type": "text"}}
    assert graph.of_type("reaction") == []
    assert [x["text"]["body"] for x in graph.of_type("text")] == ["Hey!"]


async def test_typing_is_refreshed_during_long_tasks(tmp_path, monkeypatch):
    monkeypatch.setattr("app.core.runtime.TYPING_REFRESH_SECONDS", 0.2)
    from app.channels.base import IncomingMessage
    s = build_services(make_settings(tmp_path, reactions="off"), llm=FakeLLM(lambda m, t: text("done"), delay=0.9))
    await s.start()
    try:
        await s.gateway.receive(IncomingMessage("local", OWNER, "m1", "slow one"))
        await s.queue.run_until_idle()
        reads = [e for e in s.channels["local"].sent if e["type"] == "read"]
        assert len(reads) >= 3 and all(e["typing"] for e in reads)
        assert not any(e["type"] == "reaction" for e in s.channels["local"].sent)
    finally:
        await s.stop()


def test_unknown_number_no_reply(tmp_path):
    settings, services, graph = make(tmp_path, FakeLLM())
    body = webhook_body(sender="15550009999")
    with TestClient(create_app(settings, services)) as c:
        assert c.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)}).status_code == 200
        time.sleep(0.5)
    assert graph.sent == []


def test_voice_note_is_transcribed(tmp_path, monkeypatch):
    async def fake_transcribe(settings, path):
        assert path.read_bytes() == b"OggS fake audio"
        return "remind me to call mom"
    monkeypatch.setattr("app.core.transcribe.transcribe", fake_transcribe)
    llm = FakeLLM(lambda m, t: text("ok"))
    settings, services, graph = make(tmp_path, llm)
    body = webhook_body(kind="audio", extra={"audio": {"id": "media-1", "mime_type": "audio/ogg"}})
    with TestClient(create_app(settings, services)) as c:
        c.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)})
        assert wait_for(lambda: graph.of_type("text"))
    assert llm.calls[0]["messages"][-1]["content"] == "remind me to call mom"


async def test_24h_rule_uses_template(tmp_path, caplog):
    settings = make_settings(tmp_path, **WA, whatsapp_reminder_template="reminder_v1")
    graph = Graph()
    ch = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(graph.handler)))
    recent = utcnow().isoformat()
    old = (utcnow() - timedelta(hours=30)).isoformat()
    await ch.send_proactive(OWNER, "drink water", recent)
    await ch.send_proactive(OWNER, "drink water", old)
    assert graph.sent[0]["type"] == "text"
    tpl = graph.sent[1]
    assert tpl["type"] == "template" and tpl["template"]["name"] == "reminder_v1"
    assert tpl["template"]["components"][0]["parameters"][0]["text"] == "drink water"

    settings.whatsapp_reminder_template = ""
    await ch.send_proactive(OWNER, "drink water", old)
    assert "WHATSAPP_REMINDER_TEMPLATE is not set" in caplog.text


async def test_buttons_payload(tmp_path):
    settings = make_settings(tmp_path, **WA)
    graph = Graph()
    ch = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(graph.handler)))
    await ch.send_buttons(OWNER, "Approve?", [("appr:1:yes", "Yes"), ("appr:1:no", "No")])
    btns = graph.sent[0]["interactive"]["action"]["buttons"]
    assert [b["reply"]["id"] for b in btns] == ["appr:1:yes", "appr:1:no"]


def test_failed_delivery_reports_are_logged(caplog):
    from app.channels.whatsapp import log_statuses
    data = {"entry": [{"changes": [{"value": {"statuses": [
        {"id": "wamid.X", "status": "failed", "recipient_id": "913333333333",
         "errors": [{"code": 131047, "title": "Re-engagement message",
                     "error_data": {"details": "Message failed to send because more than 24 hours have passed"}}]},
        {"id": "wamid.Y", "status": "read", "recipient_id": "911111111111"}]}}]}]}
    out = log_statuses(data)
    assert [o["status"] for o in out] == ["failed", "read"]
    assert "could NOT deliver wamid.X to 913333333333: 131047 Re-engagement message" in caplog.text
