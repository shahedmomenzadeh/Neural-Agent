"""The only engine-specific code. Uses `harness.engine` (any OpenAI-compatible
`/chat/completions` endpoint): run a prompt, optionally resume a session,
return text + session id (plus mid-turn steering via stdin)."""
import json
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).parents[1]           # the repo
AGENT_HOME = ROOT / "data" / "agent-home"   # the agent's own $HOME (stores sessions/)
WORKSPACE = ROOT / "agent"                  # where the agent works
MEMORY = WORKSPACE / "memory"               # its memory across sessions (see agent/AGENTS.md)
# The workspace is a git repo, but its history lives here, outside agent/
# (agent/ itself sits inside this project's repo). GIT_DIR points git at it.
WORKSPACE_GIT = ROOT / "data" / "workspace.git"

# The agent runs in its own container (runner.py); the harness reaches it over
# a socket. Our MCP server is a separate service the agent calls over HTTP.
RUNNER = os.environ.get("RUNNER", "127.0.0.1:9000")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8001/mcp")

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_FAST_MODEL = "gpt-4o-mini"


def read_env_file(*names):
    """Read KEY=value (or export KEY=value) lines from .env / .envrc."""
    values = {}
    for name in names:
        path = ROOT / name
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            line = line.strip().removeprefix("export ").strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("'\"")
    return values


def resolve_model(model: str | None) -> str:
    """Map logical tiers ('fast'/'strong' or legacy 'sonnet'/'opus') to configured model IDs."""
    config = {**read_env_file(".env", ".envrc"), **os.environ}
    fast = config.get("FAST_MODEL") or DEFAULT_FAST_MODEL
    strong = config.get("STRONG_MODEL") or fast
    if not model or model in ("fast", "sonnet"):
        return fast
    if model in ("strong", "opus"):
        return strong
    return model


def agent_env(extra_env: dict | None = None):
    """A clean environment: nothing from your shell leaks in, and HOME points at
    the agent's own home."""
    config = {**read_env_file(".env", ".envrc"), **os.environ}
    base_url = config.get("OPENAI_BASE_URL") or DEFAULT_BASE_URL
    api_key = config.get("OPENAI_API_KEY", "").strip()
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(ROOT),
        "HOME": str(AGENT_HOME),
        "LANG": os.environ.get("LANG", "en_US.UTF-8"),
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "TZ": os.environ.get("TZ", "UTC"),          # the person's timezone, for "at 6pm"
        "OPENAI_BASE_URL": base_url,
        "MCP_URL": config.get("MCP_URL", MCP_URL),
        "SITES_URL": config.get("SITES_URL", "http://127.0.0.1:8080"),
        "SECRETS_URL": config.get("SECRETS_URL", "http://127.0.0.1:8081"),
        "GIT_DIR": str(WORKSPACE_GIT),
        "GIT_WORK_TREE": str(WORKSPACE),
    }
    for key in ("UV_CACHE_DIR", "UV_PROJECT_ENVIRONMENT", "UV_LINK_MODE"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if api_key:
        env["OPENAI_API_KEY"] = api_key
    if extra_env:
        env.update(extra_env)
    return env


def git(*args):
    """Run git on the workspace repo (from the harness side, not as the agent)."""
    env = {**os.environ, "GIT_DIR": str(WORKSPACE_GIT), "GIT_WORK_TREE": str(WORKSPACE)}
    return subprocess.run(["git", *args], env=env, capture_output=True, text=True)


def prepare_repo():
    """Create the workspace repo the first time."""
    if not (WORKSPACE_GIT / "HEAD").exists():
        git("init", "-q", "-b", "main")
        git("config", "user.name", "agent")
        git("config", "user.email", "agent@localhost")
    # Never commit things that look like secrets, whatever the agent writes.
    # history/ is the conversation log, which has its own repo (history.py), and
    # uploads/ holds files you sent: often big, often private, so not backed up.
    (WORKSPACE_GIT / "info" / "exclude").write_text(
        ".env*\n*.key\nsecrets/\nhistory/\nuploads/\n"
        ".venv/\nvenv/\n__pycache__/\n*.pyc\n.uv-cache/\nnode_modules/\n"
    )


def prepare_home():
    """Runs in the runner before each turn: the agent's home and memory files."""
    (AGENT_HOME / "sessions").mkdir(parents=True, exist_ok=True)
    WORKSPACE.mkdir(exist_ok=True)
    prepare_repo()
    # Start with empty memory files the first time; the agent fills them in.
    (MEMORY / "notes").mkdir(parents=True, exist_ok=True)
    for name, heading in [("instructions.md", "# Standing orders"), ("index.md", "# Memory index")]:
        if not (MEMORY / name).exists():
            (MEMORY / name).write_text(heading + "\n")


def run_agent(prompt, session_id=None, more_messages=lambda: [], model="fast",
              system=None, harness=True, extra=(), on_event=None, extra_env=None):
    """Run one turn on `model` ('fast'/'strong', legacy 'sonnet'/'opus', or
    any model ID). session_id=None starts a new conversation, otherwise resumes it.
    For site chats (web/sites.py): harness=False disables shell, harness MCP,
    and writes outside sites/, and on_event sees every event live."""
    command = [
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--model", model or "fast",
        "--strong-model", "strong",
    ]
    if not harness:
        command.append("--site-chat")
    if system:
        command += ["--system", system]
    command += list(extra)
    if session_id:
        command += ["--conversation", session_id]

    host, port = RUNNER.split(":")
    sock = socket.create_connection((host, int(port)))
    stdin, stdout = sock.makefile("w"), sock.makefile("r")
    payload = {"args": command, "env": extra_env} if extra_env else command
    stdin.write(json.dumps(payload) + "\n")

    def send(text):
        stdin.write(json.dumps({"event": "user", "message": {"content": text}}) + "\n")
        stdin.flush()

    lines = queue.Queue()

    def read_stdout():
        for line in iter(stdout.readline, ""):
            lines.put(line)
        lines.put(None)  # process exited

    threading.Thread(target=read_stdout, daemon=True).start()

    send(prompt)
    results, last_check, deadline, stdin_open = [], 0, time.time() + 1800, True
    context_tokens = 0
    while True:
        if stdin_open and time.time() - last_check >= 1:
            for text in more_messages():
                send(text)
            last_check = time.time()
        if time.time() > deadline:
            sock.close()
            raise RuntimeError("agent timed out")
        try:
            line = lines.get(timeout=0.2)
        except queue.Empty:
            continue
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        event = json.loads(line)
        if on_event:
            on_event(event)
        kind = event.get("event")
        if kind == "step_update":
            step = event.get("step_update") or {}
            u = step.get("usage")
            if u:
                context_tokens = u.get("input_tokens", 0) + u.get("output_tokens", 0)
        elif kind == "result":
            res = event.get("result") or {}
            results.append(res)
            if stdin_open:
                sock.shutdown(socket.SHUT_WR)
                stdin_open = False

    sock.close()
    if not results:
        raise RuntimeError("agent exited without a result")
    last = results[-1]
    if last.get("status") != "SUCCESS":
        error = last.get("error") or last.get("status") or "unknown error"
        if session_id and "not found" in error.lower():
            print("agent: conversation not found, starting a new one")
            return run_agent(prompt, None, more_messages, model, system, harness, extra, on_event, extra_env)
        raise RuntimeError(error)
    usage = last.get("usage") or {}
    return {
        "text": "\n\n".join((r.get("response") or "").strip() for r in results if r.get("response")),
        "session_id": last.get("conversation_id", ""),
        "cost_usd": 0.0,
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "context_tokens": context_tokens,
    }


if __name__ == "__main__":
    print(run_agent(" ".join(sys.argv[1:]) or input("Enter your prompt> ")))
