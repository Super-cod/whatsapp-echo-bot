# Personal WhatsApp AI Agent

A personal assistant you message on WhatsApp. It runs on your own PC, works with any LLM provider,
remembers you, and can do real tasks: reminders, web search, reading web pages, driving its own
browser, Gmail and Google Calendar. Risky actions wait for your **Yes** on WhatsApp.

Every customer (phone number) gets an isolated database, files folder and browser profile under
`data/customers/<id>/`.

---

## 1. Set up on your PC

You need Python 3.11+. Commands are shown for Windows (PowerShell); on Linux/macOS use
`.venv/bin/python` instead of `.venv\Scripts\python.exe`.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m playwright install chromium
copy .env.example .env          # then edit .env: at least OWNER_PHONE (+countrycode...)
.venv\Scripts\python.exe scripts\setup.py
```

`setup.py` generates `ENCRYPTION_KEY`, `ADMIN_TOKEN` and `WHATSAPP_VERIFY_TOKEN` if they're missing,
and creates your customer from `OWNER_PHONE`. **Back up `ENCRYPTION_KEY`**: without it, stored logins
can't be decrypted.

### Pick a model (any provider)
Set these in `.env`, then restart. No code changes are needed.

| Provider | `.env` |
|---|---|
| Anthropic | `LLM_PROVIDER=anthropic` `LLM_MODEL=claude-sonnet-5-5` `LLM_API_KEY=...` |
| OpenAI | `LLM_PROVIDER=openai` `LLM_MODEL=gpt-5` `LLM_API_KEY=...` |
| Gemini | `LLM_PROVIDER=gemini` `LLM_MODEL=gemini-2.5-pro` `LLM_API_KEY=...` |
| OpenRouter | `LLM_PROVIDER=openrouter` `LLM_MODEL=anthropic/claude-sonnet-5-5` `LLM_API_KEY=...` |
| Ollama (local) | `LLM_PROVIDER=ollama` `LLM_MODEL=llama3.1` `LLM_BASE_URL=http://localhost:11434` |
| LM Studio (local) | `LLM_PROVIDER=lmstudio` `LLM_MODEL=<model id>` `LLM_BASE_URL=http://localhost:1234/v1` |

Without a model the agent still runs and answers "LLM not configured". For tools, pick a model that
supports function calling.

## 2. Start / stop: one command

From the project folder (on Linux/macOS use `./agent.sh` instead of `.\agent`):

| What | Command |
|---|---|
| Start everything (agent + tunnel + MCP servers) in the background | `.\agent bg` |
| Start in this window (Ctrl+C stops it) | `.\agent` |
| Stop everything | `.\agent stop` |
| Restart (after changing code or `.env`) | `.\agent restart` |
| Is it running? Show my links | `.\agent status` |

It prints your chat, history and status links plus the public webhook URL, refuses to start a second copy,
and restarts any part that crashes. Logs: `data/logs/service.log`. To also start at boot, see section 6.
For development with auto-reload: `.venv\Scripts\python.exe scripts\run_dev.py`.

### Try it without WhatsApp
- **Web chat:** open `http://localhost:8000/chat?token=<ADMIN_TOKEN>` (the token is in `.env`).
  Pick a customer and chat. Approval buttons and reactions show up here too.
- **Terminal:** `.venv\Scripts\python.exe -m app.channels.cli` (or `--phone +91...` for another customer).

Things to try once a model is set:
- `Remind me in 2 minutes to drink water`
- `Search the web for the best budget mechanical keyboards and summarise the top 3`
- `Open news.ycombinator.com in the browser and tell me the top 3 stories`
- `Remember that my favourite food is paneer tikka`, then later `what's my favourite food?`
- `/forget paneer` (works even without a model)

### Customers
```powershell
.venv\Scripts\python.exe scripts\add_customer.py +91XXXXXXXXXX "Name"
.venv\Scripts\python.exe scripts\add_customer.py +91XXXXXXXXXX --block
```
Only active customers get replies. Unknown numbers are ignored and logged (see `/admin/status`).

## 3. Connect WhatsApp

1. In the [Meta developer dashboard](https://developers.facebook.com/apps), open your app → WhatsApp → API Setup.
   Copy into `.env`: `WHATSAPP_TOKEN` (use a System User token for a permanent one) and `WHATSAPP_PHONE_NUMBER_ID`.
   App settings → Basic → **App Secret** → `WHATSAPP_APP_SECRET`.
2. Start the tunnel (also started by `run_service.py`):
   ```powershell
   winget install --id Cloudflare.cloudflared
   .venv\Scripts\python.exe scripts\start_tunnel.py
   ```
   It prints a public URL. For a URL that never changes, create a named tunnel once:
   ```powershell
   cloudflared tunnel login
   cloudflared tunnel create agent
   cloudflared tunnel route dns agent agent.yourdomain.com
   ```
   Then put this in `%USERPROFILE%\.cloudflared\config.yml`:
   ```yaml
   tunnel: agent
   credentials-file: C:\Users\<you>\.cloudflared\<tunnel-id>.json
   ingress:
     - hostname: agent.yourdomain.com
       service: http://localhost:8000
     - service: http_status:404
   ```
   Finally set `CLOUDFLARE_TUNNEL_NAME=agent` in `.env`. To use ngrok instead, set `TUNNEL_PROVIDER=ngrok`
   (and optionally `NGROK_DOMAIN`).
3. In WhatsApp → Configuration → Webhook, set the callback URL to `https://<your-public-url>/webhook/whatsapp`
   and the verify token to `WHATSAPP_VERIFY_TOKEN` from `.env`. Subscribe to the **messages** field.
4. Message your business number. You'll see 👀, then the answer, then ✅ (❌ if something failed).

**Notes**
- The free **test number** only sends to numbers you add as recipients (API Setup → "To"). That is enough
  for personal use.
- WhatsApp only delivers free-form messages within **24 hours** of your last message. For reminders after
  that, create a message template in WhatsApp Manager with one body variable (e.g. "Reminder: {{1}}"), get
  it approved, and set `WHATSAPP_REMINDER_TEMPLATE=<name>`.
- Voice notes: set `TRANSCRIBE_PROVIDER=openai` (Whisper API, uses `TRANSCRIBE_API_KEY` or `LLM_API_KEY`), or
  `local` after `pip install faster-whisper`.

## 4. Google (Gmail + Calendar), optional

1. In Google Cloud Console, create a project, enable the **Gmail API** and **Google Calendar API**, and configure
   the OAuth consent screen (add yourself as a test user).
2. Create an OAuth client of type **Web application** with this redirect URI:
   `http://localhost:8000/connect/google/callback`
3. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env` and restart.
4. On the agent PC, open `http://localhost:8000/connect/google?token=<ADMIN_TOKEN>`, pick the customer, and sign in.

Tokens are stored encrypted in that customer's database. Gmail/Calendar tools are hidden from the model until step 3.
Risk levels: search/read/list run freely; drafts and calendar create/update run with a notice; **sending email,
deleting events, and inviting attendees need your Yes**.

## 5. The agent's browser

- It uses its own Chromium with a persistent profile per customer (`data/customers/<id>/browser_profile`).
  `BROWSER_HEADLESS=false` lets you watch it, but only when you're logged in to the desktop (not as a boot service).
- **Log in to a site once by hand** (2FA works). The agent reuses the session afterwards:
  `.venv\Scripts\python.exe scripts\browser_login.py +91XXXXXXXXXX https://www.amazon.in`
- **Or store a login** that the agent fills in without the model ever seeing the password:
  `.venv\Scripts\python.exe scripts\save_login.py +91XXXXXXXXXX amazon.in`
- Reading and navigating run freely. Clicks that buy, send, submit, post or delete (and form submits) send you a
  screenshot with the target outlined in red, plus Yes/No buttons.

## 6. Run it as a server (start on boot, restart on crash)

**Windows** (in an Administrator PowerShell):
```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_service_windows.ps1
Start-ScheduledTask PersonalAgent      # start
Stop-ScheduledTask PersonalAgent       # stop
powershell -ExecutionPolicy Bypass -File scripts\install_service_windows.ps1 -Uninstall
```
Keep the PC awake while plugged in: `powercfg /change standby-timeout-ac 0` and `powercfg /change hibernate-timeout-ac 0`
(or Settings → System → Power → Screen and sleep → "When plugged in, put my device to sleep after: Never").

**Linux** (systemd):
```bash
sudo bash scripts/install_service_linux.sh
sudo systemctl start|stop|status personal-agent
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target   # stay awake
```

**After a reboot:** the service starts by itself, and so does the tunnel (with a named Cloudflare tunnel the URL stays
the same, so the webhook keeps working). Check http://localhost:8000/health.

**Logs:** `data/logs/app.log` (rotating), `data/logs/service.log`, and per customer `data/customers/<id>/logs/agent.log`.
Secrets are redacted from logs.

**Backups:** `.venv\Scripts\python.exe scripts\backup.py` writes `backups/agent-backup-<date>.zip` (browser caches
excluded, databases copied safely while running). Keep `ENCRYPTION_KEY` with your backups.

**Admin:** `http://localhost:8000/admin/status?token=<ADMIN_TOKEN>` shows customers, the job queue, failures and
ignored numbers. `/chat` and `/admin/*` only answer direct local requests that carry the token, never requests
through the tunnel.

## 7. Plug in MCP servers (more tools, no code)

Any [MCP](https://modelcontextprotocol.io) server can give the agent new abilities: files, GitHub, Notion, search,
databases and more. Copy `mcp_servers.example.json` to `mcp_servers.json`, enable the servers you want, and restart.
Each server's tools show up as `<server>__<tool>`; `/health` shows whether each server connected.

- **Local servers** use `command` + `args` (`npx`, `uvx`, `docker`, …). **Remote** ones use `url` (+ `headers`).
- `${VAR}` is filled from `.env`, so keys stay out of the config file.
- **Safety:** tools a server marks read-only run freely; anything else asks for your Yes on WhatsApp first
  (override with `risk` / `tool_risk`). Results are treated as untrusted content.
- **Isolation:** one MCP server is shared by everyone, so by default only the owner gets its tools
  (`"customers": "owner"`). Use `"all"` only for servers that don't hold personal data (e.g. web search).
- Only add servers you trust: they run on your PC with your user's permissions. A broken server is
  logged in `data/logs/mcp-<name>.log` and skipped; the agent keeps working.

## 8. Add a new tool

Create a file in `app/tools/`. It's picked up automatically on restart:

```python
# app/tools/weather.py
import httpx
from app.tools.base import Tool

class Weather(Tool):
    name = "weather"
    description = "Current weather for a city."
    parameters = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
    risk = "read"        # read = runs freely, low = runs + notice, high = needs your Yes
    external = True      # output is outside content (treated as untrusted)

    async def run(self, ctx, city):
        async with httpx.AsyncClient() as c:
            r = await c.get(f"https://wttr.in/{city}", params={"format": "3"})
        return r.text
```

- `ctx` is that customer's `CustomerContext`: `ctx.db` (their database), `ctx.files_dir`, `ctx.safe_path("x.txt")`,
  `ctx.timezone`, `ctx.services.settings`. Never reach for another customer's data.
- For `high` tools, override `preview(args)` to describe exactly what will happen (recipient, amount, site).
- Override `risk_for(ctx, args)` when the risk depends on the arguments, `available(settings)` to hide the tool
  when it isn't configured, and `notice(args)` for the low-risk note.

## 9. Tests

```powershell
.venv\Scripts\python.exe -m pytest -q
$env:LLM_LIVE_TEST=1; .venv\Scripts\python.exe -m pytest -q tests\test_llm.py   # also calls your real model
```

The tests cover per-customer isolation (DB rows, files, browser profiles), dedupe, unknown numbers, ordering,
restart recovery, approvals (yes/no/expiry/restart), prompt-injection handling, reminders firing, the WhatsApp
webhook (signature, verify, reactions, voice notes, 24h template), Google tools with a mocked API, the real
browser, redaction and backups.

## Layout
```
app/            main.py, config.py, services.py
  channels/     base.py, whatsapp.py, local_web.py (/chat), cli.py
  core/         gateway, jobs, runtime, agent, llm, memory, approvals, scheduler, security, transcribe, google_auth
  customers/    registry.py (system.db), store.py (per-customer DB), migrations/
  tools/        one file per tool group, auto-discovered
  browser/      manager.py (Playwright)
scripts/        setup, add_customer, run_dev, run_service, start_tunnel, browser_login, save_login, backup, service installers
data/           (gitignored) system.db, logs/, customers/<id>/{agent.db, files/, browser_profile/, logs/}
```
