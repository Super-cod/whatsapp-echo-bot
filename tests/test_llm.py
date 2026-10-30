import os

import pytest

from app.channels.base import IncomingMessage
from app.config import load_settings
from app.core.llm import NOT_CONFIGURED_MESSAGE, LiteLLMClient, UnconfiguredLLM, build_llm, model_string
from app.main import build_services
from tests.conftest import OWNER, make_settings
from tests.fakes import echo_llm


def msg(text, mid):
    return IncomingMessage(channel="local", sender=OWNER, message_id=mid, text=text)


async def test_not_configured_reply(services, local):
    assert isinstance(services.llm, UnconfiguredLLM)
    await services.gateway.receive(msg("hi", "m1"))
    await services.queue.run_until_idle()
    assert local.texts_to(OWNER) == [NOT_CONFIGURED_MESSAGE]


async def test_conversation_keeps_history(tmp_path):
    s = build_services(make_settings(tmp_path), llm=echo_llm())
    await s.start()
    try:
        await s.gateway.receive(msg("my name is Swayam", "m1"))
        await s.queue.run_until_idle()
        await s.gateway.receive(msg("what is my name?", "m2"))
        await s.queue.run_until_idle()
        texts = s.channels["local"].texts_to(OWNER)
        assert texts[0].startswith("You said: my name is Swayam (history: 1)")
        assert texts[1].startswith("You said: what is my name? (history: 2)")
        # The model saw the earlier exchange.
        seen = s.llm.calls[1]["messages"]
        assert any(m["role"] == "assistant" and "my name is Swayam" in m["content"] for m in seen)
    finally:
        await s.stop()


@pytest.mark.parametrize("provider,model,expected", [
    ("anthropic", "claude-sonnet-5-5", "anthropic/claude-sonnet-5-5"),
    ("openai", "gpt-5", "openai/gpt-5"),
    ("gemini", "gemini-2.5-pro", "gemini/gemini-2.5-pro"),
    ("ollama", "llama3.1", "ollama_chat/llama3.1"),
    ("lmstudio", "qwen2.5-7b", "openai/qwen2.5-7b"),
    ("openrouter", "anthropic/claude-x", "openrouter/anthropic/claude-x"),
    ("", "anthropic/claude-x", "anthropic/claude-x"),
])
def test_model_string(provider, model, expected):
    assert model_string(provider, model) == expected


def test_switching_env_changes_model(tmp_path, monkeypatch):
    """Changing LLM_PROVIDER / LLM_MODEL in .env changes the model with no code changes."""
    env = tmp_path / ".env"
    for k in ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_BASE_URL"):
        monkeypatch.delenv(k, raising=False)
    env.write_text("LLM_PROVIDER=anthropic\nLLM_MODEL=claude-sonnet-5-5\nLLM_API_KEY=x\nLLM_VISION=false\n")
    a = build_llm(load_settings(env))
    for k in ("LLM_PROVIDER", "LLM_MODEL", "LLM_API_KEY", "LLM_VISION"):
        monkeypatch.delenv(k, raising=False)
    env.write_text("LLM_PROVIDER=ollama\nLLM_MODEL=llama3.1\nLLM_BASE_URL=http://localhost:11434\nLLM_VISION=false\n")
    b = build_llm(load_settings(env))
    for k in ("LLM_PROVIDER", "LLM_MODEL", "LLM_BASE_URL", "LLM_VISION"):
        monkeypatch.delenv(k, raising=False)
    assert isinstance(a, LiteLLMClient) and a.model_name == "anthropic/claude-sonnet-5-5"
    assert isinstance(b, LiteLLMClient) and b.model_name == "ollama_chat/llama3.1"


@pytest.mark.skipif(not os.getenv("LLM_LIVE_TEST"), reason="set LLM_LIVE_TEST=1 to call the real provider from .env")
async def test_real_provider():
    s = load_settings()
    llm = build_llm(s)
    assert llm.configured, "LLM not configured in .env"
    resp = await llm.chat([{"role": "user", "content": "Reply with just the word: pong"}])
    assert "pong" in (resp.text or "").lower()


async def test_fallback_on_overload(monkeypatch, tmp_path):
    import litellm
    tried = []

    async def fake_completion(model, **kw):
        tried.append(model)
        if model == "gemini/gemini-2.5-flash":
            raise Exception("503 This model is currently experiencing high demand")
        from litellm import ModelResponse
        return ModelResponse(choices=[{"message": {"role": "assistant", "content": "pong"}}], model=model)

    monkeypatch.setattr(litellm, "acompletion", fake_completion)
    s = make_settings(tmp_path, llm_provider="gemini", llm_model="gemini-2.5-flash", llm_api_key="k",
                      llm_fallback_models=["gemini-3.5-flash-lite"], llm_vision="false")
    resp = await LiteLLMClient(s).chat([{"role": "user", "content": "hi"}])
    assert tried == ["gemini/gemini-2.5-flash", "gemini/gemini-3.5-flash-lite"]
    assert resp.text == "pong" and resp.model == "gemini/gemini-3.5-flash-lite"


async def test_no_fallback_on_real_errors(monkeypatch, tmp_path):
    import litellm
    from app.core.llm import LLMError

    async def fake_completion(model, **kw):
        raise Exception("400 invalid API key")

    monkeypatch.setattr(litellm, "acompletion", fake_completion)
    s = make_settings(tmp_path, llm_provider="gemini", llm_model="a", llm_api_key="k",
                      llm_fallback_models=["b"], llm_vision="false")
    with pytest.raises(LLMError, match="invalid API key"):
        await LiteLLMClient(s).chat([{"role": "user", "content": "hi"}])


async def test_busy_models_are_skipped_then_retried_then_friendly_message(monkeypatch, tmp_path):
    import litellm
    from app.core import llm as llm_mod
    from app.core.llm import BUSY_MESSAGE, LLMBusy
    monkeypatch.setattr(llm_mod, "BUSY_RETRY_SECONDS", 0)
    tried, down = [], {"gemini/a", "gemini/b"}

    async def fake_completion(model, **kw):
        tried.append(model)
        if model in down:
            raise Exception("429 RESOURCE_EXHAUSTED")
        from litellm import ModelResponse
        return ModelResponse(choices=[{"message": {"role": "assistant", "content": "pong"}}], model=model)

    monkeypatch.setattr(litellm, "acompletion", fake_completion)
    s = make_settings(tmp_path, llm_provider="gemini", llm_model="a", llm_api_key="k",
                      llm_fallback_models=["b", "c"], llm_vision="false")
    client = LiteLLMClient(s)
    assert (await client.chat([{"role": "user", "content": "hi"}])).model == "gemini/c"
    tried.clear()
    await client.chat([{"role": "user", "content": "hi"}])
    assert tried == ["gemini/c"]  # a and b just failed: don't wait on them again

    down.add("gemini/c")
    llm_mod._cooldown.clear()
    tried.clear()
    with pytest.raises(LLMBusy) as err:
        await client.chat([{"role": "user", "content": "hi"}])
    assert str(err.value) == BUSY_MESSAGE
    assert tried == ["gemini/a", "gemini/b", "gemini/c"] * 2  # one more round after a short wait


THINK = dict(llm_provider="gemini", llm_model="gemini-2.5-flash", llm_api_key="gemini-key", llm_vision="false",
             thinking_model="openrouter/recursive/flint-v1.0:free", openrouter_api_key="or-key")


async def test_thinking_model_goes_first_for_text_with_its_own_key(monkeypatch, tmp_path):
    import litellm
    from litellm import ModelResponse
    seen = []

    async def fake_completion(model, **kw):
        seen.append((model, kw.get("api_key")))
        return ModelResponse(choices=[{"message": {"role": "assistant", "content": "thought"}}], model=model)
    monkeypatch.setattr(litellm, "acompletion", fake_completion)
    llm = LiteLLMClient(make_settings(tmp_path, **THINK))
    resp = await llm.chat([{"role": "user", "content": "plan my day"}])
    assert seen == [("openrouter/recursive/flint-v1.0:free", "or-key")] and resp.text == "thought"

    seen.clear()  # a photo: straight to the main (vision) model, with the main key
    await llm.chat([{"role": "user", "content": [{"type": "text", "text": "what's this"},
                                                 {"type": "image_url", "image_url": {"url": "data:image/png;base64,x"}}]}])
    assert seen == [("gemini/gemini-2.5-flash", "gemini-key")]


async def test_thinking_model_trouble_falls_back_to_main_chain(monkeypatch, tmp_path):
    import litellm
    from litellm import ModelResponse
    tried = []

    async def fake_completion(model, **kw):
        tried.append(model)
        if model.startswith("openrouter/"):
            raise Exception("400 No endpoints found that support tool use")  # not transient, still falls back
        return ModelResponse(choices=[{"message": {"role": "assistant", "content": "ok"}}], model=model)
    monkeypatch.setattr(litellm, "acompletion", fake_completion)
    llm = LiteLLMClient(make_settings(tmp_path, **THINK))
    assert (await llm.chat([{"role": "user", "content": "hi"}])).model == "gemini/gemini-2.5-flash"
    assert tried == ["openrouter/recursive/flint-v1.0:free", "gemini/gemini-2.5-flash"]


async def test_no_thinking_model_without_its_key(monkeypatch, tmp_path):
    import litellm
    from litellm import ModelResponse
    tried = []

    async def fake_completion(model, **kw):
        tried.append(model)
        return ModelResponse(choices=[{"message": {"role": "assistant", "content": "ok"}}], model=model)
    monkeypatch.setattr(litellm, "acompletion", fake_completion)
    await LiteLLMClient(make_settings(tmp_path, **{**THINK, "openrouter_api_key": ""})).chat([{"role": "user", "content": "hi"}])
    assert tried == ["gemini/gemini-2.5-flash"]
