# Known Issues, Limitations & Planned Improvements

This document tracks limitations and improvement status for `Neural-Agent` (OpenAI-compatible engine edition).

---

## 1. Filesystem Permission Failure (`os error 1`) for `uv` / `.venv` on Windows/WSL Bind Mounts — **Fixed**

- **Fix implemented:**
  - Pre-created `/app/venvs` (owned by `agent`) in `Dockerfile`.
  - Mounted a dedicated native Linux Docker volume `agent-venvs:/app/venvs` in `compose.yaml` and configured `UV_CACHE_DIR=/app/venvs/.uv-cache`, `UV_PROJECT_ENVIRONMENT=/app/venvs/default`, and `UV_LINK_MODE=copy` (forwarded via `harness/agent.py`).

---

## 2. External MCP Server Support (`mcp_config.json`) — **Implemented**

- **Implemented:**
  - `harness/engine.py` reads `agent/.agents/mcp_config.json` (mounted read-only in `runner`), discovers tools via `tools/list` for both Streamable HTTP (`serverUrl` / `url`) and `stdio` (`command` / `args` / `env`) MCP servers, exposes them as `mcp__<server>__<tool>`, and routes calls back to the matching server.

---

## 3. Sending Files (Images, PDFs, Documents) to Telegram — **Implemented**

- **Implemented:**
  - Added `file_path TEXT` to `outbox` in `harness/db.py` (with `ALTER TABLE` migration for existing databases).
  - Added `send_file(path, caption="")` MCP tool in `harness/mcp_server.py` and wired it into `harness/engine.py`.
  - Mounted `./agent:/app/agent:ro` alongside `./agent/uploads` in `telegram` (`compose.yaml`), and updated `deliver()` in `channels/telegram.py` with `call_multipart` (`sendPhoto` for images, `sendDocument` for other files).

---

## 4. Multimodal Image Input in `harness/engine.py` — **Implemented**

- **Implemented:**
  - `build_user_content()` detects uploaded image attachments (`[The person uploaded a file. It's saved at ...]`) and attaches base64 `image_url` blocks (`.png`, `.jpg`, `.jpeg`, `.webp`, `.gif`, up to 10 MB).
  - Added the `view_image(path)` tool so the agent can visually inspect workspace or allowed host images.
  - `strip_image_data_urls()` replaces base64 blobs with `[image attached]` before persisting session JSON.

---

## 5. Git Exclusion for Virtual Environments & Caches — **Fixed**

- **Fixed:**
  - `prepare_repo()` in `harness/agent.py` now writes `.venv/`, `venv/`, `__pycache__/`, `*.pyc`, `.uv-cache/`, and `node_modules/` to `data/workspace.git/info/exclude`.

---

## 6. Container Runtime & Execution Limits — **Partially Addressed**

- **Implemented:**
  - `MAX_TOOL_OUTPUT` in `harness/engine.py` is configurable via environment variable (default `20000`).
  - `run_command` accepts an optional `timeout` parameter (default `300` seconds, capped at `600`).
- **Remaining intentional scope limits:**
  - `Dockerfile` keeps `python:3.12-slim` lean (`uv`, `git`, `curl`, `tzdata`) without Node.js, C/C++ toolchains, `ffmpeg`, or a headless browser.
  - Only static sites in `agent/sites/` are published by `web/sites.py`; dynamic backend servers started inside `runner` are not exposed externally.

---

## 7. Optional Tailscale for Local-Only Setups — **Implemented**

- **Implemented:**
  - Removed the Tailscale dependency from `compose.yaml`, `setup`, `onboarding/wizard.py`, and `onboarding/wizard.html`; `sites` binds to `127.0.0.1:8080` and `secrets` binds to `127.0.0.1:8081`.

---

## 8. Dynamic Host Read-Only Access via Chat (`/allow_dir`) — **Implemented**

- **Implemented:**
  - Added `settings` table (`get_setting` / `set_setting`) in `harness/db.py` and `/allow_dir` command handling (`list`, `off`, `all`, or `<path>`) in `harness/worker.py`, passing `ALLOWED_HOST_DIRS` to `runner` via `run_agent(..., extra_env=...)`.
  - Mounted `/mnt:/host:ro` in `runner` (`compose.yaml`).
  - Added `translate_host_path()` (Windows `D:\...` / `D:/...` and `/mnt/...` -> `/host/...`), `is_secret_path()` blocking (`.env*`, `*.key`, `*.pem`, `id_rsa*`, `id_ed25519*`, `.ssh`, `.aws`, `.gnupg`, `.kube`), write restriction to `WORKSPACE`, and `ALLOWED_HOST_DIRS` checks in `harness/engine.py` (`read_file`, `list_files`, `grep_search`, `view_image`).
- **Caveat:**
  - Because Docker bind mounts are static once `runner` starts, tool-level filtering enforces `ALLOWED_HOST_DIRS` and secret protection in file tools (`read_file`, `list_files`, `grep_search`, `view_image`), while `run_command` still runs in the same container namespace.
