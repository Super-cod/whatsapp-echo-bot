"""Rotating app log in data/logs/ plus one log per customer, all with secrets redacted."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from app.core.security import RedactingFilter

_FMT = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
_customer_loggers: dict[str, logging.Logger] = {}
_filter: RedactingFilter | None = None


def setup_logging(logs_dir: Path, secrets: list[str], level=logging.INFO):
    global _filter
    logs_dir.mkdir(parents=True, exist_ok=True)
    _filter = RedactingFilter(secrets)
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        if getattr(h, "_agent_handler", False):
            root.removeHandler(h)
    file_h = RotatingFileHandler(logs_dir / "app.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    console = logging.StreamHandler()
    for h in (file_h, console):
        h.setFormatter(_FMT)
        h.addFilter(_filter)
        h._agent_handler = True
        root.addHandler(h)
    for noisy in ("httpx", "httpcore", "LiteLLM", "litellm"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def customer_logger(customer_id: str, logs_dir: Path) -> logging.Logger:
    """Logger that writes to data/customers/<id>/logs/agent.log (and the main log)."""
    lg = _customer_loggers.get(customer_id)
    if lg:
        return lg
    lg = logging.getLogger(f"customer.{customer_id}")
    logs_dir.mkdir(parents=True, exist_ok=True)
    h = RotatingFileHandler(logs_dir / "agent.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(_FMT)
    if _filter:
        h.addFilter(_filter)
    lg.addHandler(h)
    _customer_loggers[customer_id] = lg
    return lg
