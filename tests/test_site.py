"""The public home page: a consent box and a button that opens WhatsApp with "Hi" to the bot."""
import httpx
from fastapi.testclient import TestClient

from app.channels.whatsapp import WhatsAppChannel
from app.main import build_services, create_app
from tests.conftest import make_settings
from tests.fakes import FakeLLM, text


def test_start_button_opens_whatsapp_with_hi(tmp_path):
    lookups = []

    def handler(req: httpx.Request):
        lookups.append(req.url.path)
        return httpx.Response(200, json={"display_phone_number": "+1 555-000-0000"})
    settings = make_settings(tmp_path, whatsapp_token="t", whatsapp_phone_number_id="1",
                             whatsapp_verify_token="v", whatsapp_app_secret="s")
    services = build_services(settings, llm=FakeLLM(lambda m, t: text("ok")))
    services.channels["whatsapp"] = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(create_app(settings, services)) as c:
        page = c.get("/", headers={"CF-Connecting-IP": "1.2.3.4"}).text
        c.get("/")
    assert 'href="https://wa.me/15550000000?text=Hi"' in page and 'id="consent"' in page
    assert "stored encrypted" in page and "all your data is encrypted" not in page.lower()
    assert len(lookups) == 1  # the bot's number is looked up once, then cached


def test_no_button_without_whatsapp(tmp_path):
    settings = make_settings(tmp_path)
    services = build_services(settings, llm=FakeLLM(lambda m, t: text("ok")))
    with TestClient(create_app(settings, services)) as c:
        page = c.get("/").text
    assert "wa.me" not in page and "isn't available" in page
