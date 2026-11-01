"""Wires the app together. One Services object per running process."""
import logging

from app.channels.base import Channel
from app.config import Settings
from app.core.gateway import Gateway
from app.core.jobs import JobQueue
from app.core.onboarding import Onboarding
from app.core.runtime import Runtime
from app.customers.registry import Customer, Registry
from app.customers.store import CustomerContext, Store

log = logging.getLogger(__name__)


class Services:
    def __init__(self, settings: Settings, llm=None):
        self.settings = settings
        self.registry = Registry(settings.data_dir)
        self.store = Store(settings.data_dir)
        self.channels: dict[str, Channel] = {}
        self.gateway = Gateway(self)
        self.onboarding = Onboarding(self)
        self.runtime = Runtime(self)
        self.queue = JobQueue(self.registry, self.runtime.handle_job, self.runtime.on_job_failure,
                              workers=settings.worker_count)
        self.llm = llm
        self.tools = None
        self.crypto = None
        self.browser = None
        self.scheduler = None
        self.memory = None
        self.mcp = None
        self.reaction_picker = None
        self.email_watch = None

    def register_channel(self, channel: Channel):
        self.channels[channel.name] = channel

    def context(self, customer: Customer) -> CustomerContext:
        return self.store.context(customer, timezone=self.settings.timezone, services=self)

    def channel_for(self, customer: Customer) -> Channel:
        """The channel the customer last wrote from, falling back to WhatsApp, then local."""
        fallbacks = ["whatsapp"] if self.settings.whatsapp_configured else []
        for name in (customer.last_channel, *fallbacks, "local"):
            if name and name in self.channels:
                return self.channels[name]
        raise RuntimeError("No channels registered")

    def seed_owner(self):
        if self.settings.owner_phone:
            c = self.registry.create_customer(self.settings.owner_phone, self.settings.owner_name)
            self.store.ensure_customer(c.id)

    async def start(self):
        self.seed_owner()
        await self.queue.start()
        if self.scheduler:
            await self.scheduler.start()
        # Load local models in the background so the first message (or mail check) isn't the one that waits.
        import asyncio
        from app.core.tasks_util import spawn
        if self.reaction_picker is not None:
            spawn(asyncio.to_thread(self.reaction_picker.load), "reaction-picker-load")
        if self.email_watch is not None and self.email_watch.student is not None:
            spawn(asyncio.to_thread(self.email_watch.student.load), "email-filter-load")
        if self.mcp and self.tools is not None:
            # Connect in the background: a first `npx` download can take a minute.
            from app.core.tasks_util import spawn
            spawn(self.mcp.start(self.tools), "mcp-start")

    async def stop(self):
        if self.scheduler:
            await self.scheduler.stop()
        await self.queue.stop()
        if self.mcp:
            await self.mcp.shutdown()
        if self.browser:
            await self.browser.shutdown()
        self.store.close_all()
        self.registry.close()
