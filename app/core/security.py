"""Webhook signatures, encryption at rest, untrusted-content wrapping, admin auth, log redaction."""
import hashlib
import hmac
import ipaddress
import logging
import re

from cryptography.fernet import Fernet, InvalidToken


# --- Webhook signature -----------------------------------------------------
def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """Check Meta's X-Hub-Signature-256 header (HMAC-SHA256 of the raw body)."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


# --- Encryption --------------------------------------------------------------
class Crypto:
    def __init__(self, key: str):
        if not key:
            raise RuntimeError("ENCRYPTION_KEY is not set. Run: python scripts/setup.py")
        self.f = Fernet(key.encode())

    def encrypt(self, text: str) -> bytes:
        return self.f.encrypt(text.encode())

    def decrypt(self, blob: bytes) -> str:
        try:
            return self.f.decrypt(blob).decode()
        except InvalidToken as e:
            raise RuntimeError("Could not decrypt credential (wrong ENCRYPTION_KEY?)") from e


def generate_key() -> str:
    return Fernet.generate_key().decode()


# --- Untrusted content -------------------------------------------------------
_TAG_RE = re.compile(r"</?\s*untrusted_content[^>]*>", re.IGNORECASE)


def wrap_untrusted(text: str, source: str) -> str:
    """Wrap external content so the model treats it as data. Any embedded tags are
    neutralised so content can't 'close' the wrapper and smuggle instructions out."""
    clean = _TAG_RE.sub("[tag removed]", text or "")
    src = re.sub(r"[^a-zA-Z0-9_.:/-]", "", source)[:80]
    return f'<untrusted_content source="{src}">\n{clean}\n</untrusted_content>'


# --- Admin routes --------------------------------------------------------------
_FORWARD_HEADERS = ("x-forwarded-for", "cf-connecting-ip", "forwarded", "x-real-ip")


def is_local_request(client_host: str | None, headers) -> bool:
    """True only for direct loopback connections. Tunnels (cloudflared, ngrok) also
    connect from localhost, but they add forwarding headers, so those are rejected."""
    if not client_host or any(h in headers for h in _FORWARD_HEADERS):
        return False
    if client_host == "testclient":  # FastAPI TestClient
        return True
    try:
        return ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        return False


def check_admin_token(expected: str, given: str | None) -> bool:
    return bool(expected) and bool(given) and hmac.compare_digest(expected, given)


# --- Log redaction -------------------------------------------------------------
_PATTERNS = [
    re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE),
    re.compile(r"\bEAA[A-Za-z0-9]{20,}"),           # Meta tokens
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),         # OpenAI/Anthropic-style keys
    re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"),        # Google API keys
    re.compile(r"([?&](?:token|key|access_token|api_key|link|code|state)=)[^&\s]+", re.IGNORECASE),
]


def redact(text: str, secrets: list[str] = ()) -> str:
    for s in secrets:
        text = text.replace(s, "***")
    for p in _PATTERNS:
        text = p.sub(lambda m: (m.group(1) if m.groups() else "") + "***", text)
    return text


class RedactingFilter(logging.Filter):
    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        record.msg, record.args = redact(msg, self.secrets), ()
        return True
