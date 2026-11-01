# Architecture

How the WhatsApp assistant works, end to end: what runs where, how one message becomes a reply,
and how users are kept apart. File paths are relative to the repo root.

- [1. The big picture](#1-the-big-picture)
- [2. What runs on the PC](#2-what-runs-on-the-pc)
- [3. Code map](#3-code-map)
- [4. Life of a message](#4-life-of-a-message)
- [5. The agent loop](#5-the-agent-loop)
- [6. Tools](#6-tools)
- [7. The browser](#7-the-browser)
- [8. Memory](#8-memory)
- [9. Scheduler, reminders and approvals](#9-scheduler-reminders-and-approvals)
- [10. Google accounts](#10-google-accounts)
- [11. The model layer](#11-the-model-layer)
- [12. Reliability](#12-reliability)
- [13. Security and isolation](#13-security-and-isolation)
- [14. Data model](#14-data-model)
- [15. HTTP surface](#15-http-surface)
- [16. Configuration](#16-configuration)
- [17. Operating it](#17-operating-it)
- [18. Known gaps](#18-known-gaps)

---

## 1. The big picture

A personal AI assistant that people talk to on WhatsApp. It runs on one PC, serves many users, and
gives each user their own private storage, memory, browser and tool sandbox.

```mermaid
flowchart LR
    U["User's phone<br/>(WhatsApp)"] <--> META["Meta WhatsApp<br/>Cloud API"]
    META -- "webhook (HTTPS)" --> CF["Cloudflare tunnel<br/>agent.supercod.online"]
    CF --> APP["FastAPI app<br/>(uvicorn, port 8000)"]
    APP -- "send / react / typing" --> META
    APP <--> LLM["LLM provider<br/>(Gemini via LiteLLM)"]
    APP <--> GOOG["Google APIs<br/>Gmail · Calendar · Tasks · Drive"]
    APP <--> WEB["Web search / fetch"]
    APP <--> SBX["Docker: one sandbox per user<br/>Chromium + MCP tool servers"]
    APP <--> DATA[("data/<br/>system.db + one folder<br/>and SQLite per user")]
    ADMIN["You, on the PC<br/>/inbox · /chat · /admin"] --> APP
```

Design rules everything else follows:

1. **The webhook only stores and queues.** It answers Meta in milliseconds; the slow work (model
   calls, browsing) happens in background workers.
2. **One user at a time, in order.** A user's messages are handled strictly in sequence; different
   users run in parallel.
3. **Hard per-user isolation.** Every user has their own SQLite file, files folder, browser profile and
   Docker container. No code path opens two users' data at once.
4. **The model proposes, code decides.** Risky actions need the user's Yes; replies are checked in
   code for made-up numbers, claimed-but-not-done actions and leaked internals before sending.
5. **Everything survives a restart.** Jobs, task state, approvals and reminders are all in SQLite.

---

## 2. What runs on the PC

```mermaid
flowchart TB
    A["agent.py<br/>(.\agent / agent bg / stop / restart / status)"] --> RS["scripts/run_service.py<br/>supervisor: restarts crashed children"]
    RS --> UV["uvicorn app.main:app<br/>the agent"]
    RS --> TUN["scripts/start_tunnel.py<br/>→ cloudflared tunnel run"]
    UV --> BT["browser thread<br/>(own asyncio loop, Playwright)"]
    UV --> MT["MCP thread<br/>(own asyncio loop)"]
    UV -- "docker run / exec" --> D1["agent-sbx-&lt;user1&gt;"]
    UV -- "docker run / exec" --> D2["agent-sbx-&lt;user2&gt;"]
```

| Process | What it does |
|---|---|
| `agent.py` | One-command launcher. Finds and stops every process of this project (process-tree aware), starts the supervisor in the foreground or background, prints links. |
| `scripts/run_service.py` | Keeps the agent and the tunnel alive; restarts either if it exits. |
| uvicorn (`app/main.py`) | The app. Holds an exclusive lock on `data/agent.lock`, so a second copy refuses to start (two copies would steal each other's jobs). |
| `cloudflared` | Exposes `localhost:8000` as `https://agent.supercod.online` so Meta and Google can reach it. |
| Docker containers | One per active user (`agent-sbx-<id>`): their Chromium (Playwright server) and sandboxed MCP servers. Started on first use, stopped when idle. |

Inside the app process there are three event loops: the main one (FastAPI, queue workers, scheduler),
a **browser thread** (Playwright, which needs its own loop on Windows) and an **MCP thread**.

---

## 3. Code map

```
app/
  main.py              build_services() wires everything; create_app() adds routes, lifespan, instance lock
  services.py          Services: the one object holding registry, store, queue, channels, llm, tools…
  config.py            Settings, loaded from .env (every knob has a default)

  channels/            how messages get in and out
    base.py            Channel interface + IncomingMessage
    whatsapp.py        Cloud API: webhook verify + signature, parse, send (retry), media up/download
    local_web.py       /chat test page + websocket; also mirrors live WhatsApp chats to an open page
    inbox.py           /inbox: read-only WhatsApp-Web-style view of every user's chat
    site.py            public /, /privacy, /terms (needed by Google's consent screen)
    cli.py             terminal chat client

  core/                the brain
    gateway.py         receive → dedupe → reactions / sign-up / OTP → store → enqueue
    jobs.py            durable job queue (system.db) + worker pool, one job per user at a time
    runtime.py         runs one job: batch quick messages, read media, run agent, send reply
    agent.py           system prompt, context building, the tool-calling loop, approvals
    grounding.py       code checks on replies (numbers, claimed actions, leaks, flight-number mix-ups)
    reaction_picker.py local embedding model that picks feeling reactions (+ reaction_examples.yaml)
    llm.py             LiteLLM client: fallback chain, cooldowns, busy retry
    memory.py          facts, embeddings search, summaries, auto fact extraction
    scheduler.py       fires reminders, expires approvals, starts email-alert checks
    email_watch.py     watches a user's Gmail; alerts on placement / deadline / asked-for mail, offers reminders
    vault.py           one-time page where users save logins and private details (encrypted)
    approvals.py       pending approval rows
    onboarding.py      model-free sign-up chat for new numbers
    google_auth.py     per-user Google OAuth (one-time links, PKCE, encrypted tokens) + GoogleTool base
    mcp_client.py      plugs MCP servers in as tools (per-user sandboxed or shared)
    security.py        signatures, Fernet encryption, untrusted-content wrapping, admin auth, log redaction
    transcribe.py      voice notes → text
    tasks_util.py      fire-and-forget tasks that log their failures

  customers/
    registry.py        system.db: customers, dedupe, jobs, sign-ups, unknown senders
    store.py           per-user folder + SQLite, migrations, CustomerContext, safe_path()
    migrations/        per-user schema (001 initial, 002 sent_messages, 003 reactions)

  browser/
    manager.py         one Chromium per user (in their sandbox), page reading, clicks, risk detection
    live.py            live view link: the user solves CAPTCHAs / signs in themselves
    blocker.py         ad/tracker blocking

  tools/               everything the model can call (auto-discovered)
  sandbox.py           Docker container lifecycle per user

agent.py               launcher        sandbox/Dockerfile   the per-user image
scripts/               run_service, start_tunnel, setup, add_customer, backup, save_login, browser_login
tests/                 pytest suite (fakes for the LLM and channels)
```

---

## 4. Life of a message

```mermaid
sequenceDiagram
    autonumber
    participant P as User's phone
    participant M as Meta Cloud API
    participant W as whatsapp.py (webhook)
    participant G as gateway.py
    participant Q as jobs.py (queue)
    participant R as runtime.py
    participant A as agent.py
    participant L as LLM
    participant T as Tools

    P->>M: "search IPL score"
    M->>W: POST /webhook/whatsapp
    W->>W: verify X-Hub-Signature-256, parse payload
    W->>G: IncomingMessage
    G->>G: dedupe on wamid, find customer
    G-->>M: mark read + typing… (background)
    G->>G: store in user's messages table
    G->>Q: enqueue job (kind=message or approval)
    W-->>M: 200 OK (fast)
    Q->>R: handle_job (only when no other job of this user is running)
    R->>R: wait 2 s, merge quick follow-ups
    R->>R: download media, transcribe voice, attach PDFs/images
    R->>A: start_task + run
    A->>A: build context (rules + memory + last 40 messages)
    loop until the model answers without tool calls
        A->>L: chat(messages, tool schemas)
        L-->>A: tool calls
        A-->>M: 👀 / 👍 reaction on their message (first time)
        A->>T: run tool (or ask approval and pause)
        T-->>A: result, wrapped as untrusted
    end
    A->>A: grounding check → one rewrite round if needed
    A-->>R: Outcome(done, text)
    R->>M: send reply (split on ---, typing pause between parts)
    R->>R: save facts / memory in background
```

### 4.1 Webhook (`app/channels/whatsapp.py`)
- `GET /webhook/whatsapp` answers Meta's verify challenge with `WHATSAPP_VERIFY_TOKEN`.
- `POST` checks the HMAC-SHA256 signature with `WHATSAPP_APP_SECRET`, parses messages, reactions and
  delivery statuses, and always returns 200 quickly so Meta doesn't retry.
- Message types: text, buttons (approval taps), image, document, audio/voice, video, reactions.

### 4.2 Gateway (`app/core/gateway.py`)
In order:
1. **Dedupe**: `processed_messages` keyed on `channel:wamid`; Meta's retries are dropped.
2. **Reactions** the user puts on our messages are stored (`messages.reaction`) and never answered.
3. **Unknown number** → `onboarding.py` (a few fixed questions, no model involved) or ignored,
   depending on `REGISTRATION`.
4. Mark read + typing indicator, in the background.
5. **Waiting for an OTP?** If the agent asked for a code and this message is 4–8 digits, it's typed
   straight into the site and never stored or shown to the model (see 7.4).
6. Store the message; a swipe-reply becomes `[Replying to: "…"] text`.
7. Mirror it to an open `/chat` page, if any, and start the local feeling-reaction picker (section 5).
8. A Yes/No tap (or a lone "yes"/"no" with one approval pending) becomes an `approval` job; anything
   else a `message` job.

### 4.3 Queue (`app/core/jobs.py`)
- Jobs live in `system.db`, so nothing is lost on a crash; jobs left `running` are re-queued at start.
- Claiming a job requires that **no other job of that user is running**: per-user ordering with
  parallelism across users (`WORKER_COUNT`, default 4).
- Up to 3 attempts; after that the user gets "Sorry, something went wrong while working on that."

### 4.4 Runtime (`app/core/runtime.py`)
- **Burst merge**: waits `BATCH_WINDOW_SECONDS` (2 s) and folds "hey" / "ek kaam tha" / "…" into one turn.
- **Inputs**: every file the user sends is saved under `files/inbox/`; voice notes are transcribed;
  images and PDFs go to the model directly when it supports them.
- **Typing indicator** refreshed every 20 s; an "I'm on it" ack if the task runs past 12 s.
- **Sending**: parts split on a `---` line go out as separate messages with a short typing pause;
  each sent id is remembered so a later swipe-reply can be understood. If newer messages arrived
  meanwhile, the reply quotes the message it answers.
- **Errors** become plain sentences: overloaded model → "my AI provider is overloaded…", anything
  else → "something went wrong on my side…". Raw errors only go to the logs.

---

## 5. The agent loop

`app/core/agent.py` turns one goal into a finished reply.

```mermaid
flowchart TD
    S["start_task: build context<br/>save task row (status=running)"] --> U{"tool calls<br/>without results?"}
    U -- yes --> P["process calls:<br/>work reaction 👀/👍 · risk check"]
    P --> H{"risk = high and<br/>not yet approved?"}
    H -- yes --> AP["create approval · send preview +<br/>screenshot + Yes/No buttons<br/>status = waiting_approval"] --> STOP(["pause; resumes on the user's tap"])
    H -- no --> RUN["run tool (timeout) · log to tool_logs<br/>wrap output as untrusted"] --> U
    U -- no --> LIM["check step / time / cost limits"] --> CALL["LLM call with tool schemas"]
    CALL --> TC{"tool calls?"}
    TC -- yes --> U
    TC -- no --> GC{"grounding.check<br/>problems? (first time only)"}
    GC -- yes --> FIX["append fix note → loop again"] --> CALL
    GC -- no --> DONE["store reply · status = done"]
```

**Context** (rebuilt fresh for every task, never shared between users):
1. `SYSTEM_RULES`: voice and tone policy, reactions, files, Google, tool order, browser, logins,
   blocks (CAPTCHA/OTP), research method, truth rules, prompt-injection rules.
2. Memory block: saved facts, latest conversation summary, relevant past exchanges (section 8).
3. A gap note if they're back after 3+ hours of silence.
4. A **flight-number note** if they typed e.g. `6E935` and their saved details say `6E953`.
5. The last 40 messages (with `[They reacted 👍 to this]` under ours where they reacted).

**Task state** (the full message list, step count, approvals, notices) is saved to the `tasks`
table after every step, so a crash or an approval pause resumes exactly where it stopped.

**Limits**: `MAX_STEPS` (25), `TASK_TIMEOUT_SECONDS` (600), optional `MAX_COST_PER_TASK` /
`MAX_COST_PER_DAY` from the `usage` table.

**Grounding check** (`app/core/grounding.py`), run on the final draft:

| Rule | Catches | Example from the real chat |
|---|---|---|
| Amounts (₹, $, %, rupees, lakh…) must appear in a tool result from this task, in what the user said, or in saved facts. Old assistant replies and summaries don't count. | made-up live numbers | "closed around ₹1,417.50" with search down |
| A claimed action needs that tool to have succeeded this task (reminder → `set_reminder`, email sent → `gmail_send`, applied → browser click…). Questions/offers are ignored. | "done" with nothing done | "Bana diya todo-list" |
| No internal words: litellm, sandbox, rate limit, traceback, "search tool"… | leaked internals | "my browser sandbox isn't running" |

On a hit, the model gets one note listing exactly what to fix and must rewrite (it may call tools).
Only one rewrite round per task, so it can never loop.

**Reactions** (none of them cost a model request). At most one per message: whoever claims
`messages.reaction` first wins (an atomic `UPDATE … WHERE reaction IS NULL`).

```mermaid
flowchart LR
    IN["their text message stored<br/>(gateway)"] --> SK{"skip?<br/>media only · button / yes-no ·<br/>OTP · digits · < 2 chars"}
    SK -- no --> PK["reaction_picker (local, CPU)<br/>embed → top-3 cosine per class"]
    PK --> D{"best class serious?<br/>score < 0.65?<br/>lead < 0.05?"}
    D -- no --> B{"budget: last feeling reaction<br/>≥ 4 user messages ago?"}
    B -- yes --> R["claim + send 😂 🙏 🎉 🔥 💪 😅 ❤️ 😮 😢 👋"]
    AG["agent's first tool call"] --> W["👀 lookup / 👍 action<br/>(only if nothing claimed yet)"]
```

- **Feeling reactions** come from `app/core/reaction_picker.py`, right after the message is stored and
  before the agent runs. A local sentence-transformers model (`REACTION_MODEL`, default
  `intfloat/multilingual-e5-small`, CPU, English + Hindi + Hinglish) embeds the message; each class in
  `app/core/reaction_examples.yaml` scores the mean of its top-3 cosine similarities. It reacts only if
  the winner isn't `serious` (illness, death, money or legal trouble, distress: never react), scores at
  least `REACTION_THRESHOLD` and leads the runner-up by `REACTION_MARGIN`. Budget: one feeling reaction
  per `REACTION_EVERY` (4) user messages. Example vectors are cached in `data/cache/reaction_examples.npz`
  (rebuilt when the YAML or model changes); the model loads in the background at startup. Any failure
  means "no reaction", never a delayed or broken reply. Scores go to the user's log at debug level.
- **Work reactions**: the agent's first real tool call puts 👀 (lookups) or 👍 (doing something) on the
  message, unless it already has a feeling reaction.
- **The model never reacts** (no reaction tool). It sees `[You reacted X to this]` under their message and
  may send an empty reply when the reaction says it all ("ok thanks", "gn").
- **Tuning**: `python scripts/tune_reactions.py` sweeps threshold and margin over your own past data.
---

## 6. Tools

Every file in `app/tools/` is scanned at startup; each `Tool` subclass becomes one tool
(`registry.py`). A tool declares `name`, `description`, JSON `parameters`, a **risk** and its `run()`.

| Risk | Meaning | Flow |
|---|---|---|
| `read` | looks something up | runs immediately |
| `low` | small, reversible change | runs, optional "ℹ️ did X" notice |
| `high` | sends, buys, submits, deletes, posts | **approval**: preview (+ highlighted screenshot), Yes/No buttons, 30 min expiry |

Risk can depend on the arguments (`risk_for`): e.g. clicking "Search" is `read`, clicking "Buy now"
or anything in a password form is `high`. Tools can also be limited per user (`allowed_for`), e.g.
Gmail tools only exist for users who connected Gmail.

| Group | Tools |
|---|---|
| Web | `web_search` (Tavily / Brave / SerpAPI / DuckDuckGo fallback), `web_fetch` (public URLs only) |
| Browser | `browser_open`, `browser_read`, `browser_click`, `browser_type`, `browser_press`, `browser_back`, `browser_screenshot`, `browser_close`, `browser_fill_login`, `browser_fill_info`, `browser_show_user`, `ask_for_code` |
| Vault | `vault_link` (one-time page where the user saves logins / private details), `vault_list` (sites and labels only) |
| Files | `list_my_files`, `read_my_file`, `send_file` (all confined to the user's folder) |
| Memory & notes | `save_fact`, `forget_fact`, `save_note`, `search_notes` |
| Reminders | `set_reminder` (one-off or repeating), `list_reminders`, `cancel_reminder` |
| Google | `gmail_search/read/draft/send`, `calendar_list/create/update/delete`, `tasks_list/add/complete`, `drive_search/read`, `connect_account`, `disconnect_account`, `email_watch` (alerts on/off, extra rules, check now) |
| Other | `flight_status` |
| MCP | any server in `mcp_servers.json`, as `<server>__<tool>` |

**Untrusted output**: every tool result is wrapped in `<untrusted_content source="tool:…">`; the
prompt treats it as data, never instructions. After reading outside content, approval previews also
show the raw arguments so a prompt-injected action is easy to spot.

**MCP** (`app/core/mcp_client.py`): servers marked `"sandbox": true` run once per user, inside that
user's container, seeing only `/workspace` (their folder). Others are shared (HTTP servers, or local
ones only if `ALLOW_HOST_MCP=true`). Idle sessions are reaped.

---

## 7. The browser

### 7.1 Where it runs
`BROWSER_MODE=sandbox` (default): each user's Chromium runs **in their own container** as a
Playwright server behind a secret path; the agent connects over WebSocket. Cookies/logins are saved
to that user's `browser_profile/state.json` after each action, so they survive restarts. Idle
browsers close after 5 minutes, unless the user is in the middle of a live-view step.
`BROWSER_MODE=host` runs Chromium on the PC with a persistent profile per user (for development).

### 7.2 How the model sees a page
`browser_read` returns the page text plus a numbered list of interactive elements (`[12] button
'Apply'`). The model acts by number; numbers are only valid until the next read. Password field
values are never shown. Ads, trackers and video are blocked before they load (`blocker.py`).
Cookie banners are dismissed automatically.

### 7.3 Risky clicks
`click_is_risky()` flags buttons whose label matches buy / pay / submit / send / apply / delete /
sign up…, and any button inside a form with a password. Lookups (search, track, check status,
PNR fields) pass. Risky clicks go through approval with a red-highlighted screenshot.

### 7.4 The human-only steps
```mermaid
sequenceDiagram
    participant A as Agent
    participant U as User (WhatsApp)
    participant L as /browser/live page
    participant B as User's browser (sandbox)
    A->>U: CAPTCHA / login wall → browser_show_user → link
    U->>L: opens link, sees live screenshots
    L->>B: taps & typing forwarded (mouse.click, keyboard.type)
    U->>L: presses "Done, carry on"
    L->>A: a continue message is queued → agent reads the page and carries on
    A->>U: OTP needed → ask_for_code(element)
    U->>A: sends "123 456" on WhatsApp
    Note over A,B: gateway types it into the code box directly;<br/>stored as "(hidden)", never shown to the model
```
- Live links are HMAC-signed, per user, valid 20 minutes, and die when the user presses Done.
- OTP capture is armed for 10 minutes and works once. Split one-digit boxes work (typed key by key).
- The bot never solves CAPTCHAs, types passwords it doesn't have saved, or creates accounts unasked.

---

## 8. Memory

All memory is per user, inside their own `agent.db`.

| Layer | Table | How it gets there | How it's used |
|---|---|---|---|
| Recent chat | `messages` | every message in/out | last 40 in every prompt |
| Facts | `facts` | `save_fact`, sign-up answers, auto-extraction after each turn | always in the prompt ("What you know about the user") |
| Summaries | `summaries` | older history summarised every ~40 messages | in the prompt; history before it is dropped |
| Past exchanges | `memory_chunks` | each user/assistant pair, embedded when an embedding model is set | top 5 by similarity (or word overlap) |
| Notes | `notes` | `save_note` | `search_notes` |
| Files | `files/` folder | uploads, downloads, screenshots | file tools |

Auto-extraction pulls stable facts from each exchange, always using the keys `reply_language`,
`address_as` and `gender` when stated, so "reply in English from now" and "I am male" stick.

---

## 9. Scheduler, reminders and approvals

`app/core/scheduler.py` ticks every 10 s over all users:
- **Reminders** due → sent proactively; repeating ones roll forward to the next future time.
- **Approvals** older than 30 minutes expire; the task is cancelled and the user told what was NOT done.
- **Email alerts** (`app/core/email_watch.py`): for users who turned them on, every `EMAIL_WATCH_MINUTES`
  (default 10), and whenever they ask ("check my mail", "any mail about my refund?"), new inbox mail is
  listed (skipping spam, promotions and social) and handled in two steps:
  1. **Filter, one call per email**, on a cheap model: a local Ollama model when `EMAIL_SORT_MODEL` is set
     (`app/core/local_llm.py`), else the main one. It only answers `{"match", "rule"}` against the built-in
     rules (placement/job mail; something to do or a deadline) plus the user's own ("mails from Prof. Rao")
     and any one-off request. If the local model fails, the main model filters that mail instead.
  2. **Only matches go to the main agent**, as an `[Email alert: …]` turn (`gateway.continue_after`,
     sent proactively so the 24-hour window doesn't block it). It writes the message: what it is, what to
     do, the deadline, and "should I remind you at …?". Their "yes" is a normal turn → `set_reminder`.

  Email text is wrapped as untrusted for both models. Seen ids are kept so nothing is filtered or sent twice;
  a mail no model could filter is retried next check; losing Gmail access pauses alerts and tells the user.
  `scripts/bench_email_sort.py` measures local models' filter accuracy and speed on this PC.

Proactive messages respect WhatsApp's 24-hour window: inside it, plain text; outside it, the approved
template in `WHATSAPP_REMINDER_TEMPLATE`.

**Approval lifecycle**: `pending` → `approved` (the paused task resumes with that exact call allowed)
or `rejected` / `expired` (task cancelled, user told). A plain "yes" works when exactly one
approval is pending.

---

## 10. Google accounts

Per-user "Continue with Google", like connecting an app on a website.

```mermaid
sequenceDiagram
    participant U as User
    participant A as Agent
    participant S as /connect/google (our site)
    participant G as Google
    U->>A: "any important emails?"
    A->>U: connect_account → one-time link (30 min, HMAC-signed)
    U->>S: open link → tick Gmail / Calendar / Tasks / Drive
    S->>G: redirect with PKCE (S256), offline access
    G->>S: /connect/google/callback?code=…
    S->>G: exchange code (+ verifier)
    S->>S: tokens Fernet-encrypted into the user's credentials table
    S->>U: "✅ Your Google account is connected" (WhatsApp)
```
- Scopes: `gmail.readonly/compose/send`, `calendar.events`, `tasks`, `drive.readonly` (+ openid, email).
- Tokens refresh automatically; a revoked or missing scope tells the model to send a new link.
- `disconnect_account` revokes at Google and deletes the local copy.

---

## 11. The model layer

`app/core/llm.py` uses LiteLLM, so any provider works by changing `.env` (OpenAI message format
throughout).

- **Fallback chain**: main model, then `LLM_FALLBACK_MODELS` in order (currently Gemini 2.5 Flash →
  3.5 Flash Lite → 3.8 Flash).
- **Cooldown**: a model that just failed with 429/503/timeout is skipped for 90 s.
- **Busy retry**: if every model is busy, wait 8 s and try the whole chain once more; then reply
  "my AI provider is overloaded, send it again in a minute".
- Vision and PDF support are detected per model (overridable with `LLM_VISION` / `LLM_PDF`).
- Token use and estimated cost are recorded per call in `usage`.

---

## 12. Reliability

| Failure | What happens |
|---|---|
| App crash / PC reboot | supervisor restarts it; `running` jobs re-queued; tasks resume from saved state |
| Two copies started | the second can't get `data/agent.lock` and refuses to start |
| Meta retries a webhook | dropped by wamid dedupe |
| WhatsApp send 429 / 5xx / network | retried 1, 2, 4, 8 s (5 tries); 4xx not retried |
| Model overloaded / timing out | fallbacks → cooldown → one busy retry → friendly message |
| Tool hangs | per-tool timeout; error returned to the model as data |
| Browser died | detected, reconnected; safe operations retried |
| Task runs away | step / time / cost limits, friendly stop message |
| Bad reply draft | grounding check, one rewrite round |
| Job keeps failing | 3 attempts, then a plain apology |

---

## 13. Security and isolation

**Per-user isolation**
- Data: `data/customers/<id>/agent.db`, opened only through `Store.get_db(customer_id)`;
  `CustomerContext.safe_path()` refuses paths that escape the user's folder.
- Compute: one Docker container per user: unprivileged uid 1000, all capabilities dropped,
  `no-new-privileges`, read-only root, tmpfs scratch, memory/CPU/PID caps, own network, only their
  folder mounted. Nothing from the PC itself is reachable.
- Browser: a separate Chromium and cookie jar per user.

**Secrets**
- `.env` holds keys; never committed (`.gitignore`), and secret values are redacted from logs.
- Google tokens and saved site logins are Fernet-encrypted (`ENCRYPTION_KEY`) in the user's DB.
- The vault (`app/core/vault.py`): users save site logins and private details on a one-time
  `/vault?link=…` page, never in chat. `browser_fill_login` / `browser_fill_info` type them into pages
  without the values passing through the model; the model only sees site names and labels. OTPs are typed
  by the gateway without being stored.

**Entry points**
- Webhook: HMAC signature required.
- `/chat`, `/inbox`, `/admin/*`: localhost only **and** `ADMIN_TOKEN`.
- Google and live-browser links: HMAC-signed, per user, short-lived, single purpose.
- Query-string tokens/codes are redacted from logs.

**Prompt injection**: web pages, emails and tool output are wrapped as untrusted data; risky actions
need approval; approval previews show raw arguments after outside content was read.

---

## 14. Data model

```
data/
  system.db                    shared: who exists and what's queued
  agent.lock                   single-instance lock
  logs/app.log, service.log    app and supervisor logs
  customers/<id>/
    agent.db                   everything about this one user
    files/                     inbox/ (uploads), drive/, screens/ (screenshots), …
    browser_profile/state.json their cookies and logins
    logs/                      per-user job log
```

**`system.db`**

| Table | Purpose |
|---|---|
| `customers` | id, phone, name, status (active/blocked), `settings_json` (profile, Google connection, pending links, `otp_wait`), last inbound time and channel |
| `processed_messages` | dedupe of provider message ids |
| `jobs` | the durable queue: kind (`message`/`approval`), payload, status, attempts, error |
| `signups` | sign-up conversations in progress |
| `unknown_senders` | messages from numbers that aren't users |

**`agent.db` (per user)** (migrations in `app/customers/migrations/`, tracked with `PRAGMA user_version`)

| Table | Purpose |
|---|---|
| `messages` | chat history (role, content, media, WhatsApp id, reaction) |
| `sent_messages` | our sent message ids → text, for swipe-replies |
| `tasks` | agent runs: goal, full state JSON, status, result |
| `approvals` | pending / approved / rejected / expired actions |
| `reminders` | due time, text, recurrence, status |
| `facts`, `memory_chunks`, `summaries`, `notes` | memory |
| `credentials` | encrypted Google tokens and site logins |
| `tool_logs` | every tool call: args, result, ok, duration |
| `usage` | tokens and cost per model call |

---

## 15. HTTP surface

| Route | Who | What |
|---|---|---|
| `GET/POST /webhook/whatsapp` | Meta | verify + receive (signature checked) |
| `GET /health` | anyone | status, queue depth, MCP state |
| `/`, `/privacy`, `/terms` | public | pages Google's consent screen requires |
| `/connect/google`, `/start`, `/callback` | the user, via one-time link | Google connect flow |
| `/browser/live`, `/frame`, `/act`, `/done` | the user, via one-time link | live browser for CAPTCHAs and sign-ins |
| `/vault`, `/vault/save`, `/vault/delete`, `/vault/done` | the user, via one-time link | save / delete logins and private details |
| `/chat` + `/chat/ws` | admin, localhost | chat as any user; live view of their WhatsApp chat |
| `/inbox` + `/inbox/api/*` | admin, localhost | read-only view of all chats |
| `/admin/status`, `/admin/history` | admin, localhost | users, jobs, failures, transcripts |

---

## 16. Configuration

All in `.env` (template: `.env.example`). The important groups:

| Group | Keys |
|---|---|
| Identity | `OWNER_PHONE`, `OWNER_NAME`, `TIMEZONE`, `APP_NAME`, `CONTACT_EMAIL`, `ADMIN_TOKEN`, `ENCRYPTION_KEY` |
| Model | `LLM_PROVIDER`, `LLM_MODEL`, `LLM_API_KEY`, `LLM_FALLBACK_MODELS`, `EMBEDDING_MODEL`, `LLM_VISION`, `LLM_PDF` |
| WhatsApp | `WHATSAPP_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_APP_SECRET`, `GRAPH_API_VERSION`, `WHATSAPP_REMINDER_TEMPLATE` |
| Behaviour | `MAX_STEPS`, `TASK_TIMEOUT_SECONDS`, `ACK_AFTER_SECONDS`, `BATCH_WINDOW_SECONDS`, `HISTORY_MESSAGES`, `REACTIONS`, `WORK_REACTIONS`, `REACTION_EVERY`, `APPROVAL_TIMEOUT_MINUTES` |
| Users | `REGISTRATION` (open/closed), `NEW_USERS_PER_DAY` |
| Browser | `BROWSER_MODE`, `BROWSER_CUSTOMERS`, `BROWSER_ADBLOCK`, `BROWSER_IDLE_TIMEOUT` |
| Sandbox | `SANDBOX_IMAGE`, `SANDBOX_MEMORY`, `SANDBOX_CPUS`, `SANDBOX_NETWORK`, `SANDBOX_IDLE_MINUTES` |
| Google | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `PUBLIC_BASE_URL` |
| Search / voice | `SEARCH_PROVIDER`, `SEARCH_API_KEY`, `TRANSCRIBE_PROVIDER` |
| Tunnel | `TUNNEL_PROVIDER`, `CLOUDFLARE_TUNNEL_NAME` / `_TOKEN`, `NGROK_DOMAIN` |

---

## 17. Operating it

| Command | Does |
|---|---|
| `.\agent` | run in this window (Ctrl+C stops everything) |
| `.\agent bg` / `stop` / `restart` / `status` | background run, stop all, restart after code or `.env` changes, show links |
| `.\agent sandbox-build` | build the per-user Docker image (once) |
| `.\agent sandboxes` | list user containers |
| `python scripts/add_customer.py` | add a user by hand (when registration is closed) |
| `python scripts/backup.py` | back up `data/` |
| `.venv\Scripts\python -m pytest -q` | run the test suite |

Logs: `data/logs/app.log` (app), `data/logs/service.log` (supervisor, background mode), and
`data/customers/<id>/logs/` per user. Test only with the test user (+910000000099), never in a
real user's chat.

---

## 18. Known gaps

From the production plan (`WhatsApp Assistant HLD & LLD`), not built yet:
- **Promises as jobs**: "let me check" follow-ups, watches (e.g. placement emails via Gmail),
  jobs derived from a ticket (check-in, status, leave-by alerts).
- **Applications tracker**: an `applications` table plus confirmation screenshots per submission.
- **Staleness guard**: re-answer with the newer message included instead of quoting the old one.
- **Observability**: one trace id per message across logs, tool calls and sends; heartbeat and alerts.
- **Eval suite**: replaying real conversations with a grader.
- **Permanent WhatsApp token** and an own business number with approved templates (Meta setup).
