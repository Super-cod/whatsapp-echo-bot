"""Voice-note transcription. TRANSCRIBE_PROVIDER = none | openai | local."""
import asyncio
import logging
from pathlib import Path

from app.config import Settings

log = logging.getLogger(__name__)
_local_model = None


async def transcribe(settings: Settings, path: Path) -> str | None:
    provider = settings.transcribe_provider
    try:
        if provider == "openai":
            import litellm
            with open(path, "rb") as f:
                resp = await litellm.atranscription(
                    model=settings.transcribe_model, file=f,
                    api_key=settings.transcribe_api_key or settings.llm_api_key or None)
            return (resp.text or "").strip() or None
        if provider == "local":
            return await asyncio.to_thread(_local, str(path))
    except Exception as e:
        log.error("Transcription failed: %s", e)
    return None


def _local(path: str) -> str | None:
    global _local_model
    from faster_whisper import WhisperModel  # pip install faster-whisper
    if _local_model is None:
        _local_model = WhisperModel("base", device="auto", compute_type="int8")
    segments, _ = _local_model.transcribe(path)
    return " ".join(s.text.strip() for s in segments).strip() or None
