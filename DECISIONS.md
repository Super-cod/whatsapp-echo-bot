# Decisions

Defaults chosen while building, with the reason. Change any of them if they don't suit you.

## Structure
- **Repo root is the project folder** (the spec's `personal-agent/`). This repo was already set up for it.
- **Agent built in one pass with tools optional.** The agent loop was written once with tool and approval support and verified milestone by milestone with tests. That avoids rewriting it at milestones 4 and 6.
- **`app/services.py`** holds the wiring (registry, store, channels, queue, LLM, tools, memory, browser) so tests can build an isolated copy against a temp folder.

## Data
- **Jobs live in `system.db`** (`jobs` table) next to the customer registry. Each job has a `customer_id`, and the claim query only picks a customer's oldest job when nothing else of theirs is running. That gives in-order, one-at-a-time processing per customer and parallelism across customers.
- **Extra columns** on `customers`: `last_inbound_at` (needed for WhatsApp's 24-hour rule) and `last_channel` (where to send reminders). Extra tables: `unknown_senders` (system.db, logs ignored numbers) and `notes` (per customer, for `save_note`).
- **Migrations** are numbered `.sql` files tracked with `PRAGMA user_version`.
- **Customer ids** are random 12-hex strings, validated by regex before any path is built, so an id can never escape `data/customers/`.
- **Each task's history is cut off at its own message** (`upto_id`). Messages are stored when they arrive, so without the cut-off a queued task would see later messages.

## Agent
- **Resume model.** Task state is the full message list for that task, saved after every LLM step and every tool result. On resume (after a crash or an approval), the loop first finishes any tool calls without results, then continues. A tool that was mid-run when the app died runs again, which can duplicate a `low` action such as a reminder. `high` actions can't repeat, because they only run once approved and the approval is recorded.
- **Recovery limit.** A job that crashed the app 3 times is marked failed, and the user is told.
- **"No" cancels the whole task.** No more model calls, and you get "OK, cancelled. I did not do this: …". Expiry does the same and sends a notice. A late "Yes" is refused.
- **Plain-text yes/no** also answers an approval, but only when exactly one approval is pending. Buttons always work.
- **Low-risk notices** are appended to the final reply as `ℹ️ …` lines rather than sent as separate messages, to avoid spamming WhatsApp.
- **`list_reminders` is `read` risk** (the spec grouped it with the low-risk reminder tools). Listing changes nothing, so a notice would be noise.
- **All tool outputs are wrapped** in `<untrusted_content>`, and any literal `untrusted_content` tags inside them are neutralised. Tools marked `external` (web, email, calendar, browser) flip `read_untrusted`. After that, every approval shows the full JSON arguments plus a warning.
- **Cost tracking** uses LiteLLM's price table (`completion_cost`). Local or unknown models count as $0, so cost limits only bite on priced models.

## Safety extras (beyond the spec)
- **No local network from tools.** `web_fetch` and `browser_open` refuse localhost and private addresses, checked on every redirect hop. This stops a web page from steering the agent into `/chat`, `/admin` or your router.
- **Admin routes** (`/chat`, `/admin/*`, `/connect/google`) need a direct loopback connection and `ADMIN_TOKEN`. Tunnels connect from localhost too, but they add forwarding headers (`CF-Connecting-IP`, `X-Forwarded-For`), and those requests are refused.
- **Browser passwords** are never shown to the model: password fields' values are blanked in `browser_read`, `browser_type` refuses password fields, and `browser_fill_login` types stored credentials directly.
- **Calendar invites count as high risk.** Creating or updating an event with attendees emails other people, so it needs approval.
- **Submitting a search box is not high risk.** `browser_type(submit=true)` on a search field is `read`; any other form submit is `high`.
- **Unknown elements are high risk.** A click on an element the agent hasn't read is treated as `high`.

## LLM
- **LiteLLM**, with `LLM_PROVIDER` mapped to a LiteLLM prefix (`anthropic`, `openai`, `gemini`, `ollama_chat`; `lmstudio`/`openai_compatible` → `openai` + `LLM_BASE_URL`). Any other provider name is passed through as the prefix (e.g. `openrouter`, `groq`, `mistral`).
- **LiteLLM is imported lazily** so startup stays fast and the app runs with no key at all.
- **Vision** is auto-detected via LiteLLM (`LLM_VISION=auto`) and can be forced.

## Memory
- **Semantic memory** uses `EMBEDDING_MODEL` when set (vectors stored as float32 blobs, cosine similarity in Python), else keyword overlap. sqlite-vec is skipped as unnecessary at personal scale.
- **Fact auto-extraction** costs one extra small LLM call per finished task. Turn it off with `MEMORY_AUTO_EXTRACT=false`.
- **`/forget <text>`** works without the LLM. `/forget everything` wipes facts, memories and summaries.

## WhatsApp
- **Webhook paths.** `/webhook/whatsapp` is the main one; `/webhook` is kept so the earlier echo-bot setup in Meta keeps working.
- **Old variable names** (`PHONE_NUMBER_ID`, `VERIFY_TOKEN`, `APP_SECRET`) are still read, and `scripts/setup.py` renames them.
- **24-hour rule.** Free-form text goes out if your last message was within 23h55m. Otherwise `WHATSAPP_REMINDER_TEMPLATE` is used (one body variable). If that isn't set, a warning is logged and text is attempted anyway.
- **Reactions** are only sent for real `wamid.` ids.

## Browser
- **Own thread and event loop.** Playwright runs on its own thread with its own (Proactor) event loop. On Windows, `uvicorn --reload` switches the main loop to one that can't spawn subprocesses, which would break Playwright.
- **One context at a time.** Using it for another customer closes the previous one first (spec: "one at a time"), and it closes after `BROWSER_IDLE_TIMEOUT`.

## Running
- **Windows service.** It's a Task Scheduler task (`S4U`, at startup, restart every minute up to 999 times) running `scripts/run_service.py`. That runner also restarts the agent and tunnel itself, with backoff. NSSM was skipped to avoid an extra download.
- **Tunnel.** A Cloudflare named tunnel gives a stable URL. Without `CLOUDFLARE_TUNNEL_NAME` you get a temporary `trycloudflare.com` URL that changes on every restart, which is fine for testing but needs a dashboard update each time.

## Sandboxes (multi-user)
- **Tools never run on the host for users.** Each customer gets their own Docker container (`agent-sbx-<id>`) running their MCP tool servers. Only their own `files` folder is mounted (`/workspace`). The container runs as non-root with `--cap-drop ALL`, `no-new-privileges`, a read-only root filesystem, tmpfs scratch space, and memory/CPU/pids limits. `host.docker.internal` is remapped to `0.0.0.0`.
- **Known limit:** on the default bridge network a container can still reach the internet, and in theory the host's LAN IP. `SANDBOX_NETWORK=none` is the fully offline option. Docker Desktop's VM boundary is the real wall.
- **Tool servers are baked into the image** (official `server-filesystem` and `mcp-server-fetch`), so nothing is downloaded at runtime and per-user startup takes about a second.
- **Discovery happens in a throwaway "discovery" sandbox** at boot. The real per-customer sessions start on first use and are reaped after `SANDBOX_IDLE_MINUTES`, and the container is stopped when its last session closes.
- **Host MCP servers are refused by default** (`ALLOW_HOST_MCP=false`). Remote `url` servers are allowed but owner-only unless configured otherwise.
- **The browser is off by default** (`BROWSER_CUSTOMERS=none`), because it runs Chromium on the host. Moving it into the sandbox is a possible next step.
- **`.\agent stop` also stops sandbox containers,** because the agent process is force-killed and can't clean up itself.
- **Browser per user, inside their sandbox (update).** Each container runs `playwright run-server` (pinned to the agent's Playwright 1.64.1). It is published only on `127.0.0.1:<random port>` with a per-customer secret path (HMAC of `ENCRYPTION_KEY`). Each customer's container is on its own Docker network (`agent-net-<id>`). Cookies are saved client-side to the customer's own `browser_profile/state.json`. `BROWSER_MODE=host` keeps the old on-PC mode.
- **Lookup forms don't need approval.** Search, PNR, tracking and "check status" forms run freely. Buy, book, pay, send, post, cancel and any form containing a password field still ask first. Risky words are matched as whole words, so "Retrieve booking" is a lookup while "Book now" is risky.
- **Ad and tracker blocking in our own code, not Brave.** A `context.route` filter (`app/browser/blocker.py`) drops requests to known ad and tracker domains, plus video and audio. It works in sandbox and host modes alike. It never blocks the page the user opened, has a per-site allowlist, and fails open: any error lets the request through, so it can't hang a page. It ships a built-in list, and `BROWSER_BLOCKLIST` adds a bigger hosts file. It doesn't touch captchas or bot checks. On indianexpress.com it blocked 23 of 106 requests, and the page loaded in about 15s instead of about 31s.
- **Brave only as a host-mode option** (`BROWSER_EXECUTABLE`). Inside the sandbox it would need Playwright's "unsafe" launch options and an unofficially supported browser, which isn't worth it now that our filter does the blocking.
