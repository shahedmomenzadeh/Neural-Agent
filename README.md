# Neural-Agent

A minimal, always-on personal AI assistant written in Python and orchestrated with Docker Compose. It connects to Telegram (and a local console), schedules one-off follow-ups and cron jobs, maintains persistent cross-session memory, serves interactive web pages locally, gates sensitive actions behind interactive approvals, and works with any OpenAI-compatible LLM API (`OPENAI_BASE_URL` + `OPENAI_API_KEY`).

## Features

- **Always-on inbox & outbox:** Messages from Telegram or the console are queued in SQLite, batched, and processed sequentially by a worker—with support for mid-turn steering when you send follow-up messages while a turn is running.
- **Any OpenAI-compatible LLM:** Works with OpenAI, OpenRouter, Gemini, DeepSeek, Ollama, or local OpenAI-compatible proxies (`host.docker.internal` supported out of the box), including reasoning models (`reasoning` / `reasoning_content`) and streaming/non-streaming responses.
- **Two-tier model routing:** Uses `FAST_MODEL` for everyday chat and delegates heavy coding, research, or HTML tasks to `STRONG_MODEL` via `delegate_strong` (or timer `model="strong"`).
- **Timers & cron schedules:** Schedule one-off follow-ups (`set_followup`) or recurring cron jobs (`create_schedule`), plus built-in hourly workspace commits (`/commit`) and nightly memory consolidation (`/dream` at 03:00).
- **Persistent memory & searchable history:** Maintains `agent/memory/instructions.md` (standing orders), `agent/memory/index.md`, and `agent/memory/notes/*.md`, backed by a read-only daily conversation log in `agent/history/`.
- **Built-in web search MCP:** Runs an internal SearXNG + Siftdog MCP stack (`searxng` + `search-api`) wired via `agent/.agents/mcp_config.json`, giving the agent `mcp__search__siftdog_search`, `mcp__search__siftdog_extract`, `mcp__search__siftdog_map`, and `mcp__search__siftdog_crawl`.
- **Local web pages & secrets manager:** Generates interactive pages served at `http://127.0.0.1:8080` (each with a live chat widget) and manages API keys at `http://127.0.0.1:8081` using `with-secrets` so raw secret values are masked from command output.
- **Interactive approvals:** Risky commands (`git push`, `gh`, `ssh`, `with-secrets`, deploys, etc.) pause and ask for your Approve / Deny confirmation via Telegram before running.
- **Optional GitHub backups:** Backs up the workspace git repo and conversation history to two private GitHub repositories through a GitHub App you own.

---

## Architecture

### System Overview

```mermaid
flowchart LR
    User(["You (Telegram / Console / Browser)"])

    subgraph Channels["Channels"]
        TG["Telegram Bot (channels/telegram.py)"]
        CON["Console (channels/console.py)"]
    end

    subgraph Harness["Harness Services"]
        SCHED["Scheduler (harness/scheduler.py)"]
        DB[("SQLite (harness.db)\nevents / timers / outbox / approvals")]
        WORK["Worker (harness/worker.py)"]
        MCP["MCP Server (harness/mcp_server.py :8001)"]
    end

    subgraph Sandbox["Isolated Agent Container"]
        RUN["Runner (harness/runner.py :9000)"]
        ENG["Engine (harness/engine.py)"]
        WS[("Workspace (/app/agent)")]
    end

    subgraph Web["Local Web UIs"]
        SITES["Sites (web/sites.py — 127.0.0.1:8080)"]
        SECRETS["Secrets (web/secrets_page.py — 127.0.0.1:8081)"]
    end

    LLM(["OpenAI-Compatible LLM API"])

    User <--> TG
    User <--> CON
    User <--> SITES
    User <--> SECRETS

    TG --> DB
    CON --> DB
    SCHED -->|"Due timers & /dream, /commit"| DB
    DB --> WORK
    WORK -->|"Outbox replies & approvals"| DB
    DB --> TG
    DB --> CON

    WORK <-->|"TCP socket :9000"| RUN
    SITES <-->|"Site chat :9000"| RUN
    RUN --> ENG
    ENG <-->|"Chat completions & tools"| LLM
    ENG <-->|"send_message, timers, approve"| MCP
    MCP --> DB
    ENG <--> WS
```

### Turn & Approval Flow

```mermaid
sequenceDiagram
    actor User
    participant TG as Telegram Channel
    participant DB as SQLite (harness.db)
    participant Worker as Worker
    participant Runner as Runner / Engine
    participant LLM as LLM API
    participant MCP as MCP Server

    User->>TG: Send message
    TG->>DB: Insert row into events (pending)
    Worker->>DB: Claim pending event
    Worker->>Runner: Open TCP :9000 + send prompt
    Runner->>LLM: POST /chat/completions
    LLM-->>Runner: Tool call (e.g. risky command)
    Runner->>MCP: approve(tool_name, input)
    MCP->>DB: Insert row into approvals (pending)
    DB->>TG: Send Approve / Deny buttons
    User->>TG: Click Approve
    TG->>DB: Update approval status = approved
    MCP-->>Runner: Approved
    Runner->>LLM: Tool result
    LLM-->>Runner: Final response
    Runner-->>Worker: Result + token usage
    Worker->>DB: Enqueue reply in outbox
    DB->>TG: Deliver reply to User
```

### Container Isolation

The `runner` container has no access to `harness.db`, your Telegram bot token, or your GitHub App key. Secrets written on `http://127.0.0.1:8081` are mounted read-only and only injected per command via `/usr/local/bin/with-secrets` (which scrubs secret values from stdout/stderr).

```mermaid
flowchart TD
    subgraph Untrusted["Runner Container (agent user)"]
        ENG["harness.engine"]
        WS_RW["./agent (workspace, memory, uploads, sites)"]
        SKILLS_RO["./agent/.agents (skills — read-only)"]
        HIST_RO["agent/history (chat logs — read-only)"]
        SEC_RO["/run/agent-secrets (read-only via with-secrets)"]
    end

    subgraph Trusted["Harness Containers (isolated from runner)"]
        HARNESS_DB["harness.db (inbox, outbox, timers, approvals)"]
        GH_KEY["github-app.json (GitHub App private key)"]
        TG_TOK["TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID"]
        SEC_UI["web.secrets_page (writes /run/agent-secrets)"]
    end

    ENG --> WS_RW
    ENG -.->|"read-only"| SKILLS_RO
    ENG -.->|"read-only"| HIST_RO
    ENG -.->|"masked via with-secrets"| SEC_RO
    SEC_UI -->|"writes"| SEC_RO
```

---

## Quick Start

> **Prerequisite:** Docker and Docker Compose (`docker compose`).

1. **Clone the repository:**

   ```bash
   git clone https://github.com/shahedmomenzadeh/Neural-Agent.git
   cd Neural-Agent
   ```

2. **Run the interactive setup wizard:**

   ```bash
   ./setup --web
   ```

   Or use the terminal wizard:

   ```bash
   ./setup
   ```

   The wizard configures your LLM endpoint & models, pairs your Telegram bot, sets your timezone, and optionally connects GitHub backups, then builds and starts the stack. See [ONBOARDING.md](ONBOARDING.md) for the full walkthrough.

3. **Local web interfaces (once running):**
   - **Agent Sites:** `http://127.0.0.1:8080`
   - **Secrets Manager:** `http://127.0.0.1:8081`

---

## Environment Variables (`.env`)

`./setup` writes `.env` next to [compose.yaml](compose.yaml). Run `./setup` again anytime to update values.

| Variable | Purpose | Default |
|---|---|---|
| `COMPOSE_PROJECT_NAME` | Compose project name for containers and volumes | directory name |
| `OPENAI_BASE_URL` | OpenAI-compatible API base URL (supports `http://host.docker.internal:<port>/v1`) | `https://api.openai.com/v1` |
| `OPENAI_API_KEY` | API key for your LLM provider (optional if your local server requires none) | — |
| `FAST_MODEL` | Model ID for regular chat turns | `gpt-4o-mini` |
| `STRONG_MODEL` | Optional model ID for `delegate_strong` and `model="strong"` timers | falls back to `FAST_MODEL` |
| `TELEGRAM_BOT_TOKEN` | Bot token from `@BotFather` | — |
| `TELEGRAM_CHAT_ID` | Authorized Telegram user chat ID | — |
| `TZ` | IANA timezone for schedules and timestamps (e.g. `America/New_York`) | `UTC` |

---

## Operations & CLI (`agentctl`)

Manage the running stack with Docker Compose:

```bash
docker compose up -d          # start all services in the background
docker compose down           # stop all services
docker compose logs -f worker # follow worker logs
docker compose logs -f runner # follow engine / LLM execution logs
```

Inspect or interact with the harness directly using `harness.agentctl`:

```bash
docker compose exec worker python -m harness.agentctl watch
docker compose exec worker python -m harness.agentctl say "hello"
docker compose exec worker python -m harness.agentctl inbox
docker compose exec worker python -m harness.agentctl timers
docker compose exec worker python -m harness.agentctl approve 3
docker compose exec worker python -m harness.agentctl deny 3
```

---

## Memory, Skills & Scheduled Maintenance

- **Standing orders & memory index:** `agent/memory/instructions.md` and `agent/memory/index.md` are loaded into every session; detailed notes live in `agent/memory/notes/`.
- **Agent skills:** Built-in skills in `agent/.agents/skills/` cover `committing`, `dreaming`, `secrets`, and `sites`, and are mounted read-only into `runner`.
- **Hourly workspace backup (`/commit`):** Runs at `0 * * * *` via `harness/commit.py`, committing workspace changes and optionally pushing to your private GitHub workspace repo.
- **Nightly dream (`/dream`):** Runs at `0 3 * * *` via `harness/dream.py` to review recent transcripts and consolidate memory notes.

---

## Project Layout

| Path | Description |
|---|---|
| `harness/` | Core loop: `worker.py`, `scheduler.py`, `runner.py`, `engine.py`, `agent.py`, `db.py`, `mcp_server.py`, `dream.py`, `commit.py`, `history.py`, `github.py`, `agentctl.py` |
| `channels/` | `telegram.py` (Telegram polling, media uploads, approval buttons) and `console.py` (stdin/stdout channel) |
| `web/` | `sites.py` + `site_chat.js` (generated pages with chat widget on `:8080`) and `secrets_page.py` (API key manager on `:8081`) |
| `onboarding/` | `wizard.py` and `wizard.html` behind `./setup` and `./setup --web` |
| `agent/` | Agent workspace (`AGENTS.md`, `.agents/skills/`, `.agents/mcp_config.json`, and runtime `memory/`, `sites/`, `uploads/`, `history/`) |
| `search-api/` | Self-hosted Siftdog + SearXNG web search MCP server bundled into `compose.yaml` |
| `bin/` | `with-secrets` wrapper that injects secrets into a single command and masks their values in output |
| `Dockerfile` & `compose.yaml` | Container build and multi-service Compose stack |
