"""Files the user sends are kept (in their own folder) and can be sent back to them."""
import base64
import json


import httpx
from fastapi.testclient import TestClient

from app.channels.base import IncomingMessage
from app.channels.whatsapp import WhatsAppChannel, parse_payload
from app.main import build_services, create_app
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM, call, text
from tests.test_whatsapp import WA, sign, wait_for, webhook_body

PDF = b"%PDF-1.4 fake ticket PNR A7I8TF 6E 935"


class Graph:
    def __init__(self):
        self.sent, self.uploads = [], []

    def handler(self, req: httpx.Request):
        if req.url.path.endswith("/media"):
            self.uploads.append(req.content)
            return httpx.Response(200, json={"id": "media-up-1"})
        if req.url.path.endswith("/messages"):
            self.sent.append(json.loads(req.content))
            return httpx.Response(200, json={"messages": [{"id": f"wamid.out{len(self.sent)}"}]})
        if "lookaside" in str(req.url):
            return httpx.Response(200, content=PDF)
        if req.url.path.endswith("/doc-1"):
            return httpx.Response(200, json={"url": "https://lookaside.example/doc-1", "mime_type": "application/pdf"})
        return httpx.Response(404)


def test_document_is_parsed():
    data = {"entry": [{"changes": [{"value": {"messages": [{
        "from": "911111111111", "id": "wamid.D", "type": "document",
        "document": {"id": "doc-1", "mime_type": "application/pdf", "filename": "IndiGo Ticket.pdf"}}]}}]}]}
    m = parse_payload(data)[0]
    assert m.media == [{"type": "document", "id": "doc-1", "mime": "application/pdf",
                        "filename": "IndiGo Ticket.pdf", "caption": ""}]


def test_ticket_is_kept_and_sent_back(tmp_path):
    """Send a ticket PDF on WhatsApp, later ask for it back: it arrives as a document."""
    settings = make_settings(tmp_path, **WA)

    def model(messages, tools):
        """Acts like the real model: first thanks for the ticket; later lists files and sends the match."""
        last_user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        last_user = last_user if isinstance(last_user, str) else last_user[0]["text"]
        if "ping me" not in last_user:
            return text("Got your ticket ✈️")
        results = [m["content"] for m in messages if m["role"] == "tool"]
        if not results:
            return call("list_my_files", query="ticket")
        if len(results) == 1:
            path = results[0].split("\n")[1].split(" (")[0]  # first line after the untrusted-content tag
            return call("send_file", path=path)
        return text("Here you go!")

    llm = FakeLLM(model)
    services = build_services(settings, llm=llm)
    graph = Graph()
    services.channels["whatsapp"] = WhatsAppChannel(settings, httpx.AsyncClient(transport=httpx.MockTransport(graph.handler)))
    with TestClient(create_app(settings, services)) as c:
        body = webhook_body(mid="wamid.doc", kind="document", extra={"document": {
            "id": "doc-1", "mime_type": "application/pdf", "filename": "IndiGo Ticket.pdf"}})
        c.post("/webhook/whatsapp", content=body, headers={"X-Hub-Signature-256": sign(body)})
        assert wait_for(lambda: any(x.get("type") == "text" for x in graph.sent))

        ctx = services.context(services.registry.by_phone(OWNER))
        saved = list((ctx.files_dir / "inbox").iterdir())
        assert len(saved) == 1 and saved[0].name.endswith("_IndiGo Ticket.pdf")
        assert saved[0].read_bytes() == PDF
        row = ctx.db.one("SELECT content, media_json FROM messages WHERE channel_message_id='wamid.doc'")
        assert "[file: " in row["content"] and json.loads(row["media_json"])[0]["path"].startswith("inbox/")
        assert "File saved for this user: inbox/" in llm.calls[0]["messages"][-1]["content"]

        # Later: ask for it back.
        body2 = webhook_body(mid="wamid.ask", body="ping me my flight ticket")
        c.post("/webhook/whatsapp", content=body2, headers={"X-Hub-Signature-256": sign(body2)})
        assert wait_for(lambda: any(x.get("type") == "document" for x in graph.sent), timeout=10)
    doc = next(x for x in graph.sent if x.get("type") == "document")
    assert doc["document"] == {"id": "media-up-1", "caption": "", "filename": "IndiGo Ticket.pdf"}
    assert graph.uploads and PDF in graph.uploads[0]


async def test_files_are_private_per_user(tmp_path):
    s = build_services(make_settings(tmp_path), llm=FakeLLM())
    await s.start()
    try:
        a = s.context(s.registry.by_phone(OWNER))
        b = s.context(s.registry.create_customer(OTHER, "Bob"))
        (a.files_dir / "inbox").mkdir(parents=True)
        (a.files_dir / "inbox" / "2026-10-29_ticket.pdf").write_bytes(PDF)
        b.extra["channel"] = "local"
        listing = s.tools.get("list_my_files")
        assert "ticket.pdf" in await listing.run(a, query="ticket")
        assert "No matching files" in await listing.run(b, query="ticket")
        send = s.tools.get("send_file")
        a_path = f"../../{a.customer_id}/files/inbox/2026-10-29_ticket.pdf"
        assert (await send.run(b, path=a_path)).startswith("Error")  # can't reach another user's file
        a.extra["channel"] = "local"
        assert (await send.run(a, path="inbox/2026-10-29_ticket.pdf")) == "Sent ticket.pdf to the user."
        doc = [e for e in s.channels["local"].sent if e["type"] == "document"][0]
        assert doc["filename"] == "ticket.pdf" and base64.b64decode(doc["data_url"].split(",", 1)[1]) == PDF
    finally:
        await s.stop()


async def test_read_my_file_reads_text_and_asks_the_model_for_pdfs(tmp_path):
    def model(messages, tools):
        content = messages[-1]["content"]
        assert isinstance(content, list) and content[1]["type"] == "file"  # the PDF went to the model
        return text("IndiGo e-ticket PNR A7I8TF Flight 6E 935 BLR-DEL 07:10")
    llm = FakeLLM(model)
    llm.model_name = "gemini/gemini-2.5-flash"
    s = build_services(make_settings(tmp_path), llm=llm)
    await s.start()
    try:
        a = s.context(s.registry.by_phone(OWNER))
        (a.files_dir / "inbox").mkdir(parents=True)
        (a.files_dir / "inbox" / "notes.txt").write_text("gate 3, terminal 3")
        (a.files_dir / "inbox" / "2026-10-29_ticket.pdf").write_bytes(PDF)
        read = s.tools.get("read_my_file")
        assert await read.run(a, path="inbox/notes.txt") == "gate 3, terminal 3"
        assert "6E 935" in await read.run(a, path="inbox/2026-10-29_ticket.pdf")
        assert (await read.run(a, path="../../etc/passwd")).startswith("Error")
    finally:
        await s.stop()
