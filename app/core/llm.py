"""Provider-agnostic LLM client. Provider and model come only from .env.

Messages and tools use the OpenAI chat format everywhere in this app; LiteLLM
translates that to Anthropic, Gemini, Ollama, LM Studio, OpenRouter, etc.
"""
import asyncio
import json
import re
import time
import logging
from dataclasses import dataclass, field

from app.config import Settings

log = logging.getLogger(__name__)

NOT_CONFIGURED_MESSAGE = (
    "LLM not configured. Add LLM_PROVIDER, LLM_MODEL and LLM_API_KEY (or LLM_BASE_URL for a "
    "local model) to .env and restart the agent.")

# LLM_PROVIDER value -> LiteLLM model prefix
_PREFIX = {
    "anthropic": "anthropic", "claude": "anthropic",
    "openai": "openai",
    "gemini": "gemini", "google": "gemini",
    "ollama": "ollama_chat",
    "openai_compatible": "openai", "lmstudio": "openai", "local": "openai", "vllm": "openai",
}


class LLMNotConfigured(RuntimeError):
    pass


class LLMError(RuntimeError):
    pass


class LLMBusy(LLMError):
    """Every model was rate-limited, overloaded or timing out: a provider problem, not a bad request."""


BUSY_MESSAGE = ("Sorry, my AI provider is overloaded right now, so I couldn't finish that. "
                "Send it again in a minute or two.")
BUSY_RETRY_SECONDS = 8
COOLDOWN_SECONDS = 90  # skip a model that just failed with 429/503/timeout, so the next try is fast
PROXY_PREFIX = "openai/"  # LLM_PROXY_MODELS are sent to LLM_PROXY_URL as an OpenAI-compatible API
BACKUP_SUFFIX = "#backup-key"  # internal marker: this entry uses LLM_BACKUP_API_KEY (stripped before the call)
# How providers say a model can't take the image/file in the request (OpenRouter: "No endpoints found that
# support image input").
_NO_MEDIA = re.compile(r"support (image|file|pdf|video) input|does not support (images|image input|vision)", re.I)
_cooldown: dict[str, float] = {}


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict


@dataclass
class LLMResponse:
    text: str | None
    tool_calls: list[ToolCall] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    model: str = ""

    def assistant_message(self) -> dict:
        """This response as an OpenAI-format message to append to the conversation."""
        msg: dict = {"role": "assistant", "content": self.text}
        if self.tool_calls:
            msg["tool_calls"] = [
                {"id": c.id, "type": "function",
                 "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
                for c in self.tool_calls]
        return msg


class LLMClient:
    """The one interface the rest of the app uses."""
    configured: bool = False
    model_name: str = ""
    supports_vision: bool = False

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResponse:
        raise NotImplementedError

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        """Embeddings for semantic memory, or None if no embedding model is set."""
        return None


class UnconfiguredLLM(LLMClient):
    async def chat(self, messages, tools=None):
        raise LLMNotConfigured(NOT_CONFIGURED_MESSAGE)


def model_string(provider: str, model: str) -> str:
    if not provider or model.startswith("openrouter/"):
        return model  # already a full LiteLLM id ("anthropic/claude-...", or an OpenRouter fallback with its own key)
    prefix = _PREFIX.get(provider, provider)
    return model if model.startswith(prefix + "/") else f"{prefix}/{model}"


class LiteLLMClient(LLMClient):
    def __init__(self, settings: Settings):
        self.s = settings
        self.configured = True
        self.model_name = model_string(settings.llm_provider, settings.llm_model)
        vision = settings.llm_vision
        if vision == "auto":
            try:
                import litellm
                self.supports_vision = bool(litellm.supports_vision(model=self.model_name))
            except Exception:
                self.supports_vision = False
        else:
            self.supports_vision = vision in ("true", "1", "yes")

    def _thinking(self) -> str | None:
        m = self.s.thinking_model
        if not m or (m.startswith("openrouter/") and not self.s.openrouter_api_key):
            return None
        return m

    def _proxy_models(self) -> list[str]:
        """LLM_PROXY_MODELS on the OpenAI-compatible server at LLM_PROXY_URL (e.g. a local CLIProxyAPI)."""
        if not self.s.llm_proxy_url:
            return []
        return [PROXY_PREFIX + m for m in self.s.llm_proxy_models]

    def _backup_models(self, models: list[str]) -> list[str]:
        """The provider's own models again, on LLM_BACKUP_API_KEY (OpenRouter fallbacks have their own key)."""
        if not self.s.llm_backup_api_key:
            return []
        return [m + BACKUP_SUFFIX for m in models if not m.startswith("openrouter/")]

    def _auth(self, model: str | None = None) -> dict:
        if model and model.endswith(BACKUP_SUFFIX):
            return {**self._auth(model[:-len(BACKUP_SUFFIX)]), "api_key": self.s.llm_backup_api_key}
        if model and model.startswith(PROXY_PREFIX):
            return {"api_base": self.s.llm_proxy_url, "api_key": self.s.llm_proxy_key or "not-needed"}
        if model and model.startswith("openrouter/") and not self.s.llm_provider == "openrouter":
            return {"api_key": self.s.openrouter_api_key}  # its own key: never send the main one there
        kw = {}
        if self.s.llm_api_key:
            kw["api_key"] = self.s.llm_api_key
        if self.s.llm_base_url:
            kw["api_base"] = self.s.llm_base_url
            if self.model_name.startswith("openai/") and not self.s.llm_api_key:
                kw["api_key"] = "not-needed"  # LM Studio etc. ignore it but the client wants one
        return kw

    async def chat(self, messages, tools=None):
        """Like _chat_once, but when every model is briefly busy (429/503, not slow timeouts),
        wait a few seconds and go through them once more before giving up."""
        try:
            return await self._chat_once(messages, tools)
        except LLMBusy as e:
            if "timeout" in f"{type(e.__cause__).__name__} {e.__cause__}".lower():
                raise
            log.warning("All models busy; retrying in %ss", BUSY_RETRY_SECONDS)
            await asyncio.sleep(BUSY_RETRY_SECONDS)
            _cooldown.clear()
            return await self._chat_once(messages, tools)

    async def _chat_once(self, messages, tools=None):
        """Try the main model, then each LLM_FALLBACK_MODELS entry, moving on only when the
        provider is overloaded / rate-limited / timing out (not for real request errors)."""
        import litellm
        chain = [self.model_name] + [model_string(self.s.llm_provider, m) for m in self.s.llm_fallback_models]
        own = [m for m in chain if not m.startswith("openrouter/")]
        backup = self._backup_models(own)  # the same models on the second key, before the OpenRouter fallbacks
        models = own + backup + [m for m in chain if m.startswith("openrouter/")]
        thinking = self._thinking()
        first = [] if _has_media(messages) else self._proxy_models() + ([thinking] if thinking else [])
        models = first + models  # text-only turn: proxy models, then the thinking model, then the main chain
        now = time.monotonic()
        # Models that failed a moment ago go last, so we don't wait on them again.
        models = [m for m in models if _cooldown.get(m, 0) <= now] + [m for m in models if _cooldown.get(m, 0) > now]
        last_error = None
        for i, model in enumerate(models):
            quick = model in first  # don't make them wait long before the main chain takes over
            kwargs = dict(model=model.removesuffix(BACKUP_SUFFIX), messages=messages, timeout=35 if quick else 60,
                          num_retries=0 if quick or model in backup else 1, drop_params=True, **self._auth(model))
            if tools:
                kwargs["tools"] = tools
            try:
                resp = await litellm.acompletion(**kwargs)
                break
            except Exception as e:
                last_error = e
                if (model in first or model in backup) and i + 1 < len(models):
                    # Any trouble with these (proxy down, busy, bad key, a model this key doesn't have): move on.
                    _cooldown[model] = time.monotonic() + COOLDOWN_SECONDS
                    log.warning("Model %s failed (%s: %s); using %s", model, type(e).__name__,
                                str(e)[:120], models[i + 1])
                    continue
                if i + 1 < len(models) and _has_media(messages) and _NO_MEDIA.search(str(e)):
                    # A text-only fallback (e.g. a big OpenRouter model) on a photo/PDF: skip to one that can see.
                    log.warning("Model %s can't read images/files; trying %s", model, models[i + 1])
                    continue
                if _is_transient(e):
                    _cooldown[model] = time.monotonic() + COOLDOWN_SECONDS
                    if i + 1 < len(models):
                        log.warning("Model %s unavailable (%s); trying %s", model, type(e).__name__, models[i + 1])
                        continue
                    log.error("All models unavailable; last: %s: %s", type(e).__name__, str(e)[:300])
                    raise LLMBusy(BUSY_MESSAGE) from e
                raise LLMError(f"{type(e).__name__}: {str(e)[:300]}") from e
        else:  # pragma: no cover - loop always breaks or raises
            raise LLMError(str(last_error))
        return self._parse(resp, model.removesuffix(BACKUP_SUFFIX))

    @staticmethod
    def _parse(resp, model: str) -> LLMResponse:
        import litellm
        msg = resp.choices[0].message
        calls = []
        for tc in getattr(msg, "tool_calls", None) or []:
            raw = tc.function.arguments or "{}"
            try:
                args = json.loads(raw) if isinstance(raw, str) else dict(raw)
            except json.JSONDecodeError:
                args = {"_invalid_json": raw}
            calls.append(ToolCall(id=tc.id or f"call_{len(calls)}", name=tc.function.name, arguments=args))
        usage = getattr(resp, "usage", None)
        try:
            cost = float(litellm.completion_cost(completion_response=resp) or 0)
        except Exception:
            cost = 0.0
        return LLMResponse(
            text=msg.content, tool_calls=calls,
            input_tokens=getattr(usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(usage, "completion_tokens", 0) or 0,
            cost=cost, model=model)

    async def embed(self, texts):
        if not self.s.embedding_model:
            return None
        import litellm
        kw = {}
        if self.s.llm_api_key:
            kw["api_key"] = self.s.llm_api_key
        if self.s.llm_base_url:
            kw["api_base"] = self.s.llm_base_url
        try:
            resp = await litellm.aembedding(model=self.s.embedding_model, input=texts, **kw)
            return [d["embedding"] for d in resp.data]
        except Exception as e:
            log.warning("Embedding failed, falling back to keyword memory: %s", e)
            return None


_TRANSIENT = ("503", "529", "429", "overloaded", "high demand", "unavailable", "rate limit",
              "ratelimit", "timeout", "timed out", "resource_exhausted", "try again later")


def _has_media(messages: list[dict]) -> bool:
    """Images or files in the conversation need a model that can see them."""
    return any(isinstance(m.get("content"), list) and any(p.get("type") in ("image_url", "file")
                                                          for p in m["content"] if isinstance(p, dict))
               for m in messages)


def _is_transient(e: Exception) -> bool:
    text = f"{type(e).__name__} {e}".lower()
    return any(t in text for t in _TRANSIENT)


def build_llm(settings: Settings) -> LLMClient:
    return LiteLLMClient(settings) if settings.llm_configured else UnconfiguredLLM()
