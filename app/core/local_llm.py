"""A small local model (Ollama) for cheap background jobs like sorting new email.

Talks to Ollama's own /api/chat so we get strict JSON output, temperature 0, no "thinking" (qwen3) and a
keep_alive that keeps the model loaded between checks. Ollama runs one request at a time on a small GPU,
so callers share a semaphore instead of piling requests up.

    EMAIL_SORT_MODEL=ollama/qwen2.5:3b      (empty = use the main LLM)
    OLLAMA_URL=http://localhost:11434
"""
import asyncio
import logging
import time

import httpx

from app.core.llm import LLMClient, LLMError, LLMResponse

log = logging.getLogger(__name__)


class OllamaClient(LLMClient):
    def __init__(self, model: str, base_url: str = "http://localhost:11434", parallel: int = 1,
                 timeout: float = 120, num_ctx: int = 8192, http: httpx.AsyncClient | None = None):
        self.model = model.removeprefix("ollama/").removeprefix("ollama_chat/")
        self.model_name = f"ollama/{self.model}"
        self.base_url = base_url.rstrip("/")
        self.configured = True
        self.num_ctx = num_ctx
        self.http = http or httpx.AsyncClient(timeout=timeout)
        self.slots = asyncio.Semaphore(max(1, parallel))

    async def chat(self, messages, tools=None, json_mode: bool = True) -> LLMResponse:
        body = {"model": self.model, "messages": messages, "stream": False, "keep_alive": "30m", "think": False,
                "options": {"temperature": 0, "num_ctx": self.num_ctx}}
        if json_mode:
            body["format"] = "json"
        async with self.slots:
            t0 = time.monotonic()
            try:
                r = await self.http.post(f"{self.base_url}/api/chat", json=body)
                if r.status_code == 400 and "think" in r.text:  # model without a thinking switch
                    body.pop("think")
                    r = await self.http.post(f"{self.base_url}/api/chat", json=body)
            except httpx.HTTPError as e:
                raise LLMError(f"Ollama unreachable at {self.base_url}: {type(e).__name__}") from e
            if r.is_error:
                raise LLMError(f"Ollama error {r.status_code}: {r.text[:200]}")
            data = r.json()
        log.debug("Ollama %s answered in %.1fs", self.model, time.monotonic() - t0)
        return LLMResponse(text=(data.get("message") or {}).get("content", ""),
                           input_tokens=data.get("prompt_eval_count", 0) or 0,
                           output_tokens=data.get("eval_count", 0) or 0, cost=0.0, model=self.model_name)


def build_sort_llm(settings) -> LLMClient | None:
    """The model for sorting email: a local Ollama model if EMAIL_SORT_MODEL says so, else None (use the main one)."""
    m = settings.email_sort_model
    if not m:
        return None
    if m.startswith(("ollama/", "ollama_chat/")):
        return OllamaClient(m, settings.ollama_url, parallel=settings.email_sort_parallel)
    log.warning("EMAIL_SORT_MODEL=%s isn't an ollama/ model; using the main LLM for email sorting", m)
    return None
