"""The vault: users save logins and private details on a one-time page (never in chat), and the agent
types them into websites without the model ever seeing them."""
import time

import httpx
import pytest

from app.core.google_auth import _sig, load_credential
from app.core.security import generate_key
from app.core.vault import check_link, clean_domain, find_login
from app.main import build_services, create_app
from tests.conftest import OTHER, OWNER, make_settings
from tests.fakes import FakeLLM, text
from tests.test_browser import _chromium_installed
from tests.test_live_browser import data_url

needs_chromium = pytest.mark.skipif(not _chromium_installed(), reason="run: python -m playwright install chromium")


async def make(tmp_path, script=None, **kw):
    s = build_services(make_settings(tmp_path, encryption_key=generate_key(),
                                     public_base_url="https://agent.example.com", **kw),
                       llm=FakeLLM(script or [text("ok")]))
    await s.start()
    return s


def client(s):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(s.settings, s)), base_url="http://t")


async def vault_link(s, customer, **kw):
    out = await s.tools.get("vault_link").run(s.context(customer), **kw)
    url = next(w for w in out.split() if w.startswith("https://"))
    assert url.startswith("https://agent.example.com/vault?link=")
    return url.split("link=", 1)[1]


def test_clean_domain():
    assert clean_domain("https://www.Amazon.in/ap/signin?x=1") == "amazon.in"
    assert clean_domain("accounts.naukri.com") == "accounts.naukri.com"
    assert clean_domain("not a site") == "" and clean_domain("localhost") == "" and clean_domain("") == ""


async def test_user_saves_login_and_detail_on_the_page_and_model_never_sees_them(tmp_path):
    s = await make(tmp_path, [text("Got it, signing in now.")])
    try:
        owner = s.registry.by_phone(OWNER)
        link = await vault_link(s, owner, site="https://www.naukri.com/login", reason="Save your Naukri login")
        async with client(s) as c:
            page = await c.get("/vault", params={"link": link})
            assert page.status_code == 200 and "naukri.com" in page.text and "Save your Naukri login" in page.text
            assert page.headers["cache-control"] == "no-store" and "frame-ancestors 'none'" in page.headers[
                "content-security-policy"]

            r = await c.post("/vault/save", params={"link": link},
                             json={"kind": "login", "site": "www.naukri.com", "username": "me@x.com",
                                   "password": "hunter2-secret"})
            assert r.status_code == 200 and r.json()["logins"] == [
                {"site": "naukri.com", "username": "me@x.com", "updated": r.json()["logins"][0]["updated"]}]
            assert "hunter2" not in r.text
            r = await c.post("/vault/save", params={"link": link},
                             json={"kind": "info", "label": "PAN number", "value": "ABCDE1234F"})
            assert r.json()["info"] == [{"key": "pan_number", "label": "PAN number"}]
            bad = await c.post("/vault/save", params={"link": link},
                               json={"kind": "login", "site": "nope", "username": "a", "password": "b"})
            assert bad.status_code == 400

            # Stored encrypted, not in plain text.
            ctx = s.context(owner)
            raw = ctx.db.one("SELECT encrypted_blob FROM credentials WHERE service = 'login:naukri.com'")[0]
            assert b"hunter2" not in raw
            assert load_credential(ctx, "login:naukri.com")["password"] == "hunter2-secret"
            assert find_login(ctx, "www.naukri.com")[0] == "naukri.com"

            # The model's view: sites and labels only.
            listed = await s.tools.get("vault_list").run(ctx)
            assert "naukri.com" in listed and "PAN number" in listed
            assert "hunter2" not in listed and "ABCDE1234F" not in listed and "me@x.com" not in listed

            # Done: the link stops working and the agent carries on, told what changed but not the values.
            assert (await c.post("/vault/done", params={"link": link})).json() == {"ok": True}
            assert (await c.get("/vault", params={"link": link})).status_code == 410
            assert (await c.post("/vault/save", params={"link": link},
                                 json={"kind": "info", "label": "x", "value": "y"})).status_code == 410
        note = ctx.db.one("SELECT content FROM messages WHERE role = 'user' ORDER BY id DESC LIMIT 1")[0]
        assert "login for naukri.com" in note and "PAN number" in note
        assert "hunter2" not in note and "ABCDE1234F" not in note
    finally:
        await s.stop()


async def test_delete_and_links_are_per_user_and_single_current(tmp_path):
    s = await make(tmp_path)
    try:
        owner = s.registry.by_phone(OWNER)
        bob = s.registry.create_customer(OTHER, "Bob")
        s.store.ensure_customer(bob.id)
        old = await vault_link(s, owner)
        link = await vault_link(s, owner)
        assert check_link(s, old) is None  # a newer link cancels the old one
        async with client(s) as c:
            await c.post("/vault/save", params={"link": link},
                         json={"kind": "login", "site": "amazon.in", "username": "u", "password": "p"})
            r = await c.post("/vault/delete", params={"link": link}, json={"item": "login:amazon.in"})
            assert r.json()["logins"] == []
            assert (await c.post("/vault/delete", params={"link": link}, json={"item": "google"})).status_code == 400

            # Tampering with the customer id in the link fails the signature.
            cid, nonce, exp, sig = link.split(".")
            assert (await c.get("/vault", params={"link": f"{bob.id}.{nonce}.{exp}.{sig}"})).status_code == 410
            # Expired links are refused even with a valid signature.
            past = int(time.time()) - 5
            expired = f"{cid}.{nonce}.{past}.{_sig(s.settings.admin_token, 'vault', cid, nonce, past)}"
            assert (await c.get("/vault", params={"link": expired})).status_code == 410
        assert load_credential(s.context(bob), "login:amazon.in") is None
    finally:
        await s.stop()


async def test_vault_unavailable_without_encryption_key(tmp_path):
    s = build_services(make_settings(tmp_path), llm=FakeLLM([text("ok")]))
    await s.start()
    try:
        out = await s.tools.get("vault_link").run(s.context(s.registry.by_phone(OWNER)))
        assert out.startswith("Error")
    finally:
        await s.stop()


LOGIN_PAGE = """<html><body><form><label>Email <input id=u name=email></label>
<label>Password <input id=p type=password name=pw></label><label>PAN <input id=pan name=pan></label>
<button type=submit>Sign in</button></form></body></html>"""


@needs_chromium
async def test_browser_fills_saved_login_and_detail(tmp_path):
    s = await make(tmp_path)
    try:
        owner = s.registry.by_phone(OWNER)
        ctx = s.context(owner)
        await s.browser.open(ctx, data_url(LOGIN_PAGE))
        await s.browser.read(ctx)
        # No saved login for this page -> the agent is pointed to the vault.
        out = await s.tools.get("browser_fill_login").run(ctx, username_element_id=1, password_element_id=2)
        assert out.startswith("Error") and "vault_link" in out

        from app.core.google_auth import save_credential
        save_credential(ctx, "info:pan_number", {"label": "PAN number", "value": "ABCDE1234F"})
        elements = s.browser._sessions[ctx.customer_id].elements
        pan_id = next(i for i, e in elements.items() if "pan" in (e.get("label") or "").lower())
        pw_id = next(i for i, e in elements.items() if e.get("password"))
        assert (await s.tools.get("browser_fill_info").run(ctx, element_id=pw_id, label="PAN number")).startswith("Error")
        out = await s.tools.get("browser_fill_info").run(ctx, element_id=pan_id, label="pan number")
        assert "ABCDE1234F" not in out and "Typed" in out
        page = s.browser._sessions[ctx.customer_id].page
        assert await page.evaluate("() => document.getElementById('pan').value") == "ABCDE1234F"
        assert (await s.tools.get("browser_fill_info").run(ctx, element_id=pan_id, label="passport")).startswith("Error")
    finally:
        await s.stop()
