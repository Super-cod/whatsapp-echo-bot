"""Loads all settings from .env / environment. Nothing secret is hardcoded."""
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _float(v: str | None, default: float) -> float:
    try:
        return float(v) if v not in (None, "") else default
    except ValueError:
        return default


def _int(v: str | None, default: int) -> int:
    return int(_float(v, default))


@dataclass
class Settings:
    data_dir: Path = ROOT / "data"
    host: str = "127.0.0.1"
    port: int = 8000
    timezone: str = "Asia/Kolkata"
    owner_phone: str = ""
    owner_name: str = "Owner"
    app_name: str = "Supercod Assistant"  # shown on the public home/privacy pages
    contact_email: str = ""  # shown on the public pages (Google requires a contact)
    admin_token: str = ""
    encryption_key: str = ""

    # LLM
    llm_provider: str = ""
    llm_model: str = ""
    llm_api_key: str = ""
    llm_base_url: str = ""
    llm_fallback_models: list = field(default_factory=list)  # tried in order when the main model is overloaded
    llm_backup_api_key: str = ""  # a second key for the same provider: the main models again when the first hits its limit
    llm_vision: str = "auto"  # auto | true | false
    llm_pdf: str = "auto"  # can the model read PDFs? auto | true | false
    # Tried first for text-only turns (e.g. a free OpenRouter reasoning model); the main chain above handles
    # images/PDFs and takes over whenever the thinking model is busy or fails.
    thinking_model: str = ""
    openrouter_api_key: str = ""
    # Models on a local OpenAI-compatible server (e.g. CLIProxyAPI), tried first for text-only turns, in order.
    llm_proxy_url: str = ""
    llm_proxy_models: list = field(default_factory=list)
    llm_proxy_key: str = ""
    embedding_model: str = ""

    # Agent limits
    max_steps: int = 25  # research needs a few searches + page reads
    task_timeout_seconds: int = 600
    max_cost_per_task: float = 0.0  # 0 = unlimited
    max_cost_per_day: float = 0.0
    ack_after_seconds: float = 12.0  # the typing indicator and 👀 cover shorter waits
    reactions: str = "off"  # automatic reactions: off | errors (❌ only) | all (👀 ✅ ❌)
    log_level: str = "INFO"  # DEBUG also logs reaction-picker scores to each user's log (for tuning)
    single_instance: bool = True  # refuse to start if another copy holds data/agent.lock
    work_reactions: bool = True  # 👀 when the agent searches, 👍 when it does something
    reaction_every: int = 4  # at most one feeling reaction (😂 🙏 🎉 …) per this many user messages
    feeling_reactions: bool = True  # feeling reactions from the local embedding picker (no LLM calls)
    reaction_model: str = "intfloat/multilingual-e5-small"
    reaction_threshold: float = 0.88
    reaction_margin: float = 0.01
    action_notices: bool = False  # append "ℹ️ Did X" lines after low-risk actions (the model says it anyway)
    worker_count: int = 4
    history_messages: int = 40
    batch_window_seconds: float = 2.0  # wait this long to answer quick follow-up messages together
    summarize_after: int = 40
    memory_auto_extract: bool = True

    # WhatsApp
    whatsapp_token: str = ""
    whatsapp_phone_number_id: str = ""
    whatsapp_verify_token: str = ""
    whatsapp_app_secret: str = ""
    graph_api_version: str = "v25.0"
    whatsapp_reminder_template: str = ""
    whatsapp_template_language: str = "en_US"

    # Transcription
    transcribe_provider: str = "none"  # none | openai | local
    transcribe_model: str = "whisper-1"
    transcribe_api_key: str = ""

    # Web search
    search_provider: str = "duckduckgo"  # tavily | brave | serpapi | duckduckgo
    search_api_key: str = ""

    # Safety
    approval_timeout_minutes: int = 30
    registration: str = "open"  # open = new numbers get a sign-up chat | closed = only add_customer.py
    new_users_per_day: int = 20

    # Scheduler
    scheduler_interval_seconds: int = 10
    email_watch_minutes: int = 10  # how often email alerts look at a user's Gmail; 0 = feature off
    email_sort_model: str = ""  # e.g. ollama/qwen2.5:3b to sort mail on this PC; empty = main LLM
    email_sort_parallel: int = 1  # requests sent to the local model at once
    email_filter_model: str = ""  # checkpoint folder of the small local filter model (app/core/email_student.py)
    ollama_url: str = "http://localhost:11434"

    # Google
    google_client_id: str = ""
    google_client_secret: str = ""
    public_base_url: str = "http://localhost:8000"

    # Browser
    browser_mode: str = "sandbox"  # sandbox = each user's browser runs in their own container | host = on this PC
    browser_customers: str = "all"  # who may use the browser: none | owner | all
    browser_headless: bool = True
    browser_adblock: bool = True  # drop requests to ad/tracker domains (cleaner pages for the model)
    browser_block_media: bool = True  # skip video/audio downloads
    browser_blocklist: str = ""  # optional extra hosts file (e.g. StevenBlack) on top of the built-in list
    browser_adblock_allow: list = field(default_factory=list)  # sites that break with blocking
    browser_executable: str = ""  # host mode only: e.g. Brave's brave.exe instead of Playwright's Chromium
    browser_idle_timeout: int = 300

    # Tunnel
    tunnel_provider: str = "cloudflare"  # cloudflare | ngrok | none
    cloudflare_tunnel_name: str = ""
    cloudflare_tunnel_token: str = ""
    ngrok_domain: str = ""

    # MCP servers (extra tools); see mcp_servers.example.json
    mcp_config: Path = ROOT / "mcp_servers.json"
    allow_host_mcp: bool = False  # run non-sandboxed local MCP servers directly on this PC?

    # Per-customer sandboxes (Docker)
    sandbox_image: str = "personal-agent-sandbox:1"
    sandbox_memory: str = "1536m"  # room for Chromium
    sandbox_cpus: float = 1.0
    sandbox_network: str = "bridge"  # bridge = internet access; none = fully offline
    sandbox_idle_minutes: int = 20

    extra: dict = field(default_factory=dict)

    @property
    def llm_configured(self) -> bool:
        if not self.llm_model:
            return False
        # Local OpenAI-compatible servers (Ollama, LM Studio) don't need a key.
        return bool(self.llm_api_key or self.llm_base_url or self.llm_provider == "ollama")

    @property
    def whatsapp_configured(self) -> bool:
        return all([self.whatsapp_token, self.whatsapp_phone_number_id,
                    self.whatsapp_verify_token, self.whatsapp_app_secret])

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)

    def secret_values(self) -> list[str]:
        vals = [self.llm_api_key, self.llm_backup_api_key, self.llm_proxy_key, self.openrouter_api_key,
                self.whatsapp_token, self.whatsapp_app_secret,
                self.whatsapp_verify_token, self.admin_token, self.encryption_key,
                self.google_client_secret, self.search_api_key, self.transcribe_api_key,
                self.cloudflare_tunnel_token]
        return [v for v in vals if v and len(v) >= 6]


def load_settings(env_file: Path | None = None) -> Settings:
    load_dotenv(env_file or ROOT / ".env", override=False)
    e = os.environ.get
    return Settings(
        data_dir=Path(e("DATA_DIR") or ROOT / "data"),
        host=e("HOST", "127.0.0.1"),
        port=_int(e("PORT"), 8000),
        timezone=e("TIMEZONE", "Asia/Kolkata"),
        owner_phone=e("OWNER_PHONE", ""),
        owner_name=e("OWNER_NAME", "Owner"),
        app_name=e("APP_NAME", "Supercod Assistant"),
        contact_email=e("CONTACT_EMAIL", ""),
        admin_token=e("ADMIN_TOKEN", ""),
        encryption_key=e("ENCRYPTION_KEY", ""),
        llm_provider=e("LLM_PROVIDER", "").strip().lower(),
        llm_model=e("LLM_MODEL", "").strip(),
        llm_api_key=e("LLM_API_KEY", ""),
        llm_base_url=e("LLM_BASE_URL", ""),
        llm_fallback_models=[m.strip() for m in e("LLM_FALLBACK_MODELS", "").split(",") if m.strip()],
        llm_backup_api_key=e("LLM_BACKUP_API_KEY", "").strip(),
        llm_vision=e("LLM_VISION", "auto").lower(),
        llm_pdf=e("LLM_PDF", "auto").lower(),
        thinking_model=e("THINKING_MODEL", "").strip(),
        openrouter_api_key=e("OPENROUTER_API_KEY", ""),
        llm_proxy_url=e("LLM_PROXY_URL", "").strip(),
        llm_proxy_models=[m.strip() for m in e("LLM_PROXY_MODELS", "").split(",") if m.strip()],
        llm_proxy_key=e("LLM_PROXY_KEY", ""),
        embedding_model=e("EMBEDDING_MODEL", ""),
        max_steps=_int(e("MAX_STEPS"), 25),
        task_timeout_seconds=_int(e("TASK_TIMEOUT_SECONDS"), 600),
        max_cost_per_task=_float(e("MAX_COST_PER_TASK"), 0.0),
        max_cost_per_day=_float(e("MAX_COST_PER_DAY"), 0.0),
        ack_after_seconds=_float(e("ACK_AFTER_SECONDS"), 12.0),
        reactions=e("REACTIONS", "off").strip().lower(),
        log_level=e("LOG_LEVEL", "INFO").strip().upper() or "INFO",
        reaction_every=_int(e("REACTION_EVERY"), 4),
        feeling_reactions=_bool(e("FEELING_REACTIONS"), True),
        reaction_model=e("REACTION_MODEL", "intfloat/multilingual-e5-small").strip(),
        reaction_threshold=_float(e("REACTION_THRESHOLD"), 0.88),
        reaction_margin=_float(e("REACTION_MARGIN"), 0.01),
        work_reactions=_bool(e("WORK_REACTIONS"), True),
        action_notices=_bool(e("ACTION_NOTICES"), False),
        worker_count=_int(e("WORKER_COUNT"), 4),
        history_messages=_int(e("HISTORY_MESSAGES"), 40),
        batch_window_seconds=_float(e("BATCH_WINDOW_SECONDS"), 2.0),
        summarize_after=_int(e("SUMMARIZE_AFTER"), 40),
        memory_auto_extract=_bool(e("MEMORY_AUTO_EXTRACT"), True),
        # Accept the older un-prefixed names too.
        whatsapp_token=e("WHATSAPP_TOKEN", ""),
        whatsapp_phone_number_id=e("WHATSAPP_PHONE_NUMBER_ID") or e("PHONE_NUMBER_ID", ""),
        whatsapp_verify_token=e("WHATSAPP_VERIFY_TOKEN") or e("VERIFY_TOKEN", ""),
        whatsapp_app_secret=e("WHATSAPP_APP_SECRET") or e("APP_SECRET", ""),
        graph_api_version=e("GRAPH_API_VERSION", "v25.0"),
        whatsapp_reminder_template=e("WHATSAPP_REMINDER_TEMPLATE", ""),
        whatsapp_template_language=e("WHATSAPP_TEMPLATE_LANGUAGE", "en_US"),
        transcribe_provider=e("TRANSCRIBE_PROVIDER", "none").lower(),
        transcribe_model=e("TRANSCRIBE_MODEL", "whisper-1"),
        transcribe_api_key=e("TRANSCRIBE_API_KEY", ""),
        search_provider=e("SEARCH_PROVIDER", "duckduckgo").lower(),
        search_api_key=e("SEARCH_API_KEY", ""),
        approval_timeout_minutes=_int(e("APPROVAL_TIMEOUT_MINUTES"), 30),
        registration=e("REGISTRATION", "open").strip().lower(),
        new_users_per_day=_int(e("NEW_USERS_PER_DAY"), 20),
        scheduler_interval_seconds=_int(e("SCHEDULER_INTERVAL_SECONDS"), 10),
        email_watch_minutes=_int(e("EMAIL_WATCH_MINUTES"), 10),
        email_sort_model=e("EMAIL_SORT_MODEL", "").strip(),
        email_sort_parallel=_int(e("EMAIL_SORT_PARALLEL"), 1),
        email_filter_model=e("EMAIL_FILTER_MODEL", "").strip(),
        ollama_url=e("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
        google_client_id=e("GOOGLE_CLIENT_ID", ""),
        google_client_secret=e("GOOGLE_CLIENT_SECRET", ""),
        public_base_url=e("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"),
        browser_mode=e("BROWSER_MODE", "sandbox").strip().lower(),
        browser_customers=e("BROWSER_CUSTOMERS", "all").strip().lower(),
        browser_headless=_bool(e("BROWSER_HEADLESS"), True),
        browser_adblock=_bool(e("BROWSER_ADBLOCK"), True),
        browser_block_media=_bool(e("BROWSER_BLOCK_MEDIA"), True),
        browser_blocklist=e("BROWSER_BLOCKLIST", ""),
        browser_adblock_allow=[x.strip() for x in e("BROWSER_ADBLOCK_ALLOW", "").split(",") if x.strip()],
        browser_executable=e("BROWSER_EXECUTABLE", ""),
        browser_idle_timeout=_int(e("BROWSER_IDLE_TIMEOUT"), 300),
        tunnel_provider=e("TUNNEL_PROVIDER", "cloudflare").lower(),
        cloudflare_tunnel_name=e("CLOUDFLARE_TUNNEL_NAME", ""),
        cloudflare_tunnel_token=e("CLOUDFLARE_TUNNEL_TOKEN", ""),
        mcp_config=Path(e("MCP_CONFIG") or ROOT / "mcp_servers.json"),
        allow_host_mcp=_bool(e("ALLOW_HOST_MCP"), False),
        sandbox_image=e("SANDBOX_IMAGE", "personal-agent-sandbox:1"),
        sandbox_memory=e("SANDBOX_MEMORY", "1536m"),
        sandbox_cpus=_float(e("SANDBOX_CPUS"), 1.0),
        sandbox_network=e("SANDBOX_NETWORK", "bridge"),
        sandbox_idle_minutes=_int(e("SANDBOX_IDLE_MINUTES"), 20),
        ngrok_domain=e("NGROK_DOMAIN", ""),
    )
