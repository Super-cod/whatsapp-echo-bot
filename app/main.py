"""FastAPI app: startup/shutdown, routes."""
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.browser.manager import BrowserManager
from app.channels.local_web import LocalChannel, build_router as local_router
from app.channels.whatsapp import WhatsAppChannel, build_router as whatsapp_router
from app.config import Settings, load_settings
from app.core.llm import build_llm
from app.core.google_auth import build_router as google_router
from app.core.mcp_client import MCPManager
from app.core.memory import Memory
from app.core.security import Crypto
from app.core.scheduler import Scheduler
from app.logging_setup import setup_logging
from app.sandbox import DockerSandbox
from app.services import Services
from app.tools.registry import ToolRegistry

log = logging.getLogger(__name__)


def build_services(settings: Settings, llm=None, tools=None) -> Services:
    services = Services(settings, llm=llm or build_llm(settings))
    services.tools = ToolRegistry(settings, tools)
    services.scheduler = Scheduler(services)
    services.memory = Memory(services)
    sandbox = DockerSandbox(settings)  # one container per customer: their tools and their browser
    services.browser = BrowserManager(settings, sandbox=sandbox)
    services.mcp = MCPManager(settings, settings.mcp_config, sandbox=sandbox)
    if settings.encryption_key:
        services.crypto = Crypto(settings.encryption_key)
    services.register_channel(LocalChannel())
    services.register_channel(WhatsAppChannel(settings))
    return services


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    settings = settings or load_settings()
    if services is None:
        setup_logging(settings.data_dir / "logs", settings.secret_values())
        services = build_services(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await services.start()
        log.info("Agent started. LLM configured: %s, WhatsApp configured: %s",
                 settings.llm_configured, settings.whatsapp_configured)
        yield
        await services.stop()

    app = FastAPI(title="Personal Agent", lifespan=lifespan)
    app.state.services = services
    app.include_router(local_router(services))
    app.include_router(whatsapp_router(services))
    app.include_router(google_router(services))

    @app.get("/health")
    async def health():
        return {
            "status": "ok",
            "llm_configured": settings.llm_configured,
            "whatsapp_configured": settings.whatsapp_configured,
            "queue_depth": services.queue.depth(),
            "last_job_at": services.queue.last_job_at,
            "mcp_servers": dict(services.mcp.status) if services.mcp else {},
        }

    return app


def __getattr__(name):
    # `uvicorn app.main:app` builds the app lazily so importing this module stays cheap.
    if name == "app":
        global app
        app = create_app()
        return app
    raise AttributeError(name)
