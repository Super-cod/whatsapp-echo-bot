import pytest

from app.config import Settings
from app.main import build_services

OWNER = "+911111111111"
OTHER = "+922222222222"


def make_settings(tmp_path, **kw) -> Settings:
    base = dict(data_dir=tmp_path / "data", admin_token="test-admin-token",
                owner_phone=OWNER, owner_name="Owner", ack_after_seconds=30,
                encryption_key="", worker_count=2, scheduler_interval_seconds=1,
                memory_auto_extract=False, reactions="all", action_notices=True,
                batch_window_seconds=0, mcp_config=tmp_path / "no-mcp.json",
                browser_customers="all", browser_mode="host", registration="closed", work_reactions=False,
                feeling_reactions=False)
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def settings(tmp_path):
    return make_settings(tmp_path)


@pytest.fixture
async def services(settings):
    s = build_services(settings)
    await s.start()
    yield s
    await s.stop()


@pytest.fixture
def local(services):
    return services.channels["local"]


@pytest.fixture(autouse=True)
def _fresh_llm_cooldowns():
    from app.core import llm
    llm._cooldown.clear()
    yield
    llm._cooldown.clear()


@pytest.fixture(autouse=True)
def _no_send_retry_waits(monkeypatch):
    from app.channels.whatsapp import WhatsAppChannel
    monkeypatch.setattr(WhatsAppChannel, "RETRY_DELAYS", (0, 0, 0, 0))
