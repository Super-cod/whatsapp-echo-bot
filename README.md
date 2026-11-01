# Personal WhatsApp AI Agent

A personal assistant you message on WhatsApp. It runs on your own PC, works with any LLM provider,
remembers you, and can do real tasks: reminders, web search, reading web pages, driving its own
browser, and each user's own Gmail, Calendar, Tasks and Drive. Risky actions wait for your **Yes** on WhatsApp.

Every customer (phone number) gets an isolated database, files folder and browser profile under
`data/customers/<id>/`.

---

## 1. Set up on your PC

You need Python 3.11+. Commands are shown for Windows (PowerShell); on Linux/macOS use
`.venv/bin/python` instead of `.venv\Scripts\python.exe`.

```powershell
python -m venv .venv
# CPU-only torch first (for the local reaction picker; the default CUDA build is several GB)
.venv\Scripts\python.exe -m pip install torch --index-url https://download.pytorch.org/whl/cpu
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe -m playwright install chromium
copy .env.example .env          # then edit .env: at least OWNER_PHONE (+countrycode...)
.venv\Scripts\python.exe scripts\setup.py
```

Feeling reactions (😂 🙏 🎉 …) are picked by a small local model
(`intfloat/multilingual-e5-small`, downloaded once, about 470 MB; English, Hindi and Hinglish) with no AI requests. Turn them off
with `FEELING_REACTIONS=false`; tune them with `python scripts/tune_reactions.py`.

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

### New users sign themselves up
When a new number messages the bot, it runs a short sign-up chat (name, city, what they want help with), then
creates their profile and their own separate database, memory and sandbox. The questions are in
`app/core/onboarding.py` (`QUESTIONS`). Profiles show in `/admin/status`.

- `REGISTRATION=closed` turns sign-ups off (only numbers you add yourself can use it).
- `NEW_USERS_PER_DAY` (default 20) caps sign-ups so strangers can't burn your AI quota.
- With Meta's **test number**, a person can only message the bot after you add them under
  **WhatsApp → API Setup → "To" → Manage phone number list** (max 5). A real business number has no such list.

Add or block someone by hand:
```powershell
.venv\Scripts\python.exe scripts\add_customer.py +91XXXXXXXXXX "Name"
.venv\Scripts\python.exe scripts\add_customer.py +91XXXXXXXXXX --block
```
Blocked numbers get no reply and can't sign up again.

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

## 4. Google (Gmail, Calendar, Tasks, Drive), optional

Every user connects **their own** Google account, like "Continue with Google" on a website. They ask the bot
for something like "check my email"; it sends a one-time link (30 minutes, single use). They tick what to share
(Gmail, Calendar, Tasks, Drive), sign in with Google and get a WhatsApp confirmation. Nobody types a password into
the bot. "Disconnect Google" revokes access and deletes the tokens.

One-time setup by the admin:
1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the **Gmail API**,
   **Google Calendar API**, **Google Tasks API** and **Google Drive API**.
2. **OAuth consent screen**: user type *External*, app name, your email. Add the scopes `gmail.readonly`,
   `gmail.compose`, `gmail.send`, `calendar.events`, `tasks` and `drive.readonly`.
   - *Testing* status: only Gmail addresses you add as **test users** can connect, and Google expires their access
     after 7 days.
   - *Publish app* (In production, unverified): up to 100 users, no expiry. Users see a "Google hasn't verified
     this app" screen and tap *Advanced → Go to (app)*.
3. **Credentials → Create OAuth client ID → Web application**, with authorized redirect URIs
   `https://<your public URL>/connect/google/callback` and `http://localhost:8000/connect/google/callback`.
4. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`, then `.\agent restart`.

Tokens are stored encrypted in that user's own database. A user only sees the Google tools for what they shared.
Google Keep has no API for personal accounts, so notes and to-dos go to Google Tasks.

**Email alerts**: tell the bot "tell me when placement or important mail comes". It checks the user's Gmail
every `EMAIL_WATCH_MINUTES` (default 10) and messages them about placement/job mail and important mail with a
task or deadline (never promos, OTPs or spam), offering a reminder before the deadline. Add your own rules
("also tell me about mails from my HOD"), say "check my mail" (or "any mail about my refund?") for an instant
check, or "stop email alerts". Each new mail is first checked by a cheap filter model; only matches reach the
main AI. Set `EMAIL_SORT_MODEL=ollama/<model>` to run that filter free on this PC; pick the model with
`.venv\Scripts\python.exe scripts\bench_email_sort.py`.
Risk levels: search/read/list run freely; drafts, tasks and calendar create/update run with a notice; **sending
email, deleting events and inviting attendees need the user's Yes**. To connect someone from the PC instead, open
`http://localhost:8000/connect/google?token=<ADMIN_TOKEN>`.

## 5. Every user's own browser

- **Each user gets their own Chromium inside their own sandbox container** (section 7), so the agent can browse,
  search and fill forms for them, e.g. "check my PNR A7I8TF, last name Sharma". Nothing runs on this PC, and users
  never share a browser, cookies or logins. A user's cookies are kept in their own folder
  (`data/customers/<id>/browser_profile/state.json`), so they stay logged in across restarts.
- **Lookups run freely:** opening pages, searching, and submitting lookup forms (PNR / booking reference, tracking
  number, "Check status", "Retrieve booking"). **Anything that buys, books, pays, sends, posts or signs in** shows
  the user a screenshot with the button outlined in red, plus Yes/No buttons.
- **Log in to a site once by hand** for a user (2FA works); their sandboxed browser reuses the session:
  `.venv\Scripts\python.exe scripts\browser_login.py +91XXXXXXXXXX https://www.amazon.in`
- **Or keep it in their vault**: say "save my Amazon password" on WhatsApp and the bot sends a one-time link
  to a private page where the user types the login (or details like an address). It's stored encrypted and
  typed into sites for them; the model never sees it. From the PC:
  `.venv\Scripts\python.exe scripts\save_login.py +91XXXXXXXXXX amazon.in`
- `BROWSER_MODE=host` runs the browser on this PC instead (not recommended for other people);
  `BROWSER_CUSTOMERS=none | owner | all` limits who gets a browser at all.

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

## 7. Tools in a sandbox per user (MCP servers)

Every user's tools run in **their own Docker container**, never directly on this PC. A user's container sees only
their own folder (`data/customers/<id>/files`, mounted as `/workspace`); no user can see another's container or
anything else on the PC. Containers run as an unprivileged user with all Linux capabilities dropped, read-only
system files and memory/CPU/process limits. They start the first time a user needs a tool and stop after
`SANDBOX_IDLE_MINUTES` of quiet.

**One-time setup:** start Docker Desktop, then

```powershell
.\agent sandbox-build      # builds the sandbox image (a few minutes, first time only)
.\agent restart
.\agent sandboxes          # see users' containers
```

The tools come from [MCP](https://modelcontextprotocol.io) servers listed in `mcp_servers.json` (copy
`mcp_servers.example.json`). Each server's tools show up as `<server>__<tool>`; `/health` shows each server's state.

- `"sandbox": true` runs a separate copy of the server for each user, inside their container. The image ships the
  official **filesystem** (the user's own files) and **fetch** (read web pages) servers; to add others, install them
  in `sandbox/Dockerfile` and rebuild.
- `"url"` servers are remote and shared, so they're owner-only unless you set `"customers"`.
- A plain local `command` would run directly on this PC, so it's **refused** unless you set `ALLOW_HOST_MCP=true`.
- **Approvals:** tools a server marks read-only run freely; anything else asks the user's Yes on WhatsApp first
  (override with `risk` / `tool_risk`). Results are treated as untrusted content.
- `${VAR}` is filled from `.env`. A broken server is logged in `data/logs/mcp-<name>.log` and skipped.
- `SANDBOX_NETWORK=none` cuts the containers off from the internet entirely (fetch then won't work).

The same container also runs **that user's own browser** (section 5). Each user's container sits on its own Docker
network, and their browser is reachable only from this PC's loopback, through a secret per-user address.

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
