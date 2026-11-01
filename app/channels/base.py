"""The Channel interface. WhatsApp, the local web chat and the CLI all implement it."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class IncomingMessage:
    channel: str
    sender: str                  # phone number as the channel reports it
    message_id: str              # provider id, used for dedupe and reactions
    text: str = ""
    button_id: str | None = None  # set when the user tapped a button
    media: list[dict] = field(default_factory=list)  # [{"type": "audio"|"image", "id": ..., "mime": ...}]
    reply_to: str | None = None  # provider id of the message the user swiped to reply to
    reaction: str | None = None  # set when they reacted to `reply_to` ("" = removed their reaction)


class Channel(ABC):
    name: str = "base"

    async def parse_incoming(self, request) -> list[IncomingMessage]:
        """Turn a webhook request into messages. Push-style channels can skip this."""
        return []

    @abstractmethod
    async def send_text(self, to: str, text: str, reply_to: str | None = None) -> str | None:
        """Send a message (quoting `reply_to` if given). Returns the provider's message id."""

    @abstractmethod
    async def send_buttons(self, to: str, text: str, buttons: list[tuple[str, str]]) -> None:
        """buttons: [(button_id, title), ...]"""

    @abstractmethod
    async def send_reaction(self, to: str, message_id: str, emoji: str) -> None: ...

    async def mark_read(self, to: str, message_id: str, typing: bool = False) -> None:
        """Show the message as read (blue ticks) and optionally a 'typing…' indicator."""

    async def send_image(self, to: str, path: Path, caption: str = "") -> None:
        await self.send_text(to, f"[image: {path.name}] {caption}".strip())

    async def send_document(self, to: str, path: Path, caption: str = "", filename: str | None = None) -> str | None:
        """Send a file (PDF, document, photo, video). Returns the provider message id, or None on failure."""
        return await self.send_text(to, f"[file: {filename or Path(path).name}] {caption}".strip())

    async def send_proactive(self, to: str, text: str, last_inbound_at: str | None) -> None:
        """A message we start (reminders). Channels with messaging windows override this."""
        await self.send_text(to, text)

    async def download_media(self, media: dict) -> tuple[bytes, str] | None:
        """Return (bytes, mime) for an incoming media item, if the channel supports it."""
        return None
