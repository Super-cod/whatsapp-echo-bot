"""An open /chat page shows the WhatsApp side of a chat live; with no page open nothing is sent anywhere."""
import json

import httpx

from app.channels.base import IncomingMessage
from app.channels.whatsapp import WhatsAppChannel
from app.core.tasks_util import drain
from app.main import build_services
from tests.conftest import OWNER, make_settings
from tests.fakes import FakeLLM, text


class FakeSocket:
    def __init__(self):
        self.events = []

    async def send_text(self, data):
        self.events.append(json.loads(data))


async def test_whatsapp_chat_shows_live_on_the_open_page(tmp_path):
    settings = make_settings(tmp_path, whatsapp_token="t", whatsapp_phone_number_id="1", whatsapp_app_secret="x",
                             whatsapp_verify_token="v")
    s = build_services(settings, llm=FakeLLM([text("Hey! What's up?")]), tools=[])
    graph = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"messages": [{"id": "wamid.out1"}]}))))
    graph.watchers.append(s.channels["local"].show)
    s.channels["whatsapp"] = graph
    await s.start()
    try:
        page = FakeSocket()
        s.channels["local"].sockets[OWNER] = {page}
        await s.gateway.receive(IncomingMessage("whatsapp", OWNER, "wamid.in1", "hello"))
        await s.queue.run_until_idle()
        await drain()
        kinds = [(e["type"], e.get("text")) for e in page.events]
        assert ("incoming", "hello") in kinds and ("text", "Hey! What's up?") in kinds
        assert all(e["via"] == "whatsapp" for e in page.events)
        assert s.channels["local"].sent == []  # mirrored, not recorded as local traffic

        # Page closed: nothing to push to, and nothing breaks.
        s.channels["local"].sockets.clear()
        await graph.send_text(OWNER, "later")
    finally:
        await s.stop()
