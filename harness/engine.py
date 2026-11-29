"""OpenAI-compatible agent engine using Python stdlib only.

Reads NDJSON prompts from stdin (`{"event": "user", "message": {"content": ...}}`),
runs an OpenAI `/chat/completions` tool-calling loop in the workspace, and emits
`init`, `step_update`, and `result` NDJSON events on stdout.
"""
import argparse
import html as html_lib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

WORKSPACE = Path.cwd().resolve()
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:8001/mcp")
MAX_TURNS_IN_LOOP = 40
MAX_TOOL_OUTPUT = 20000

DENY_CMD_PATTERN = re.compile(
    r"(?:^|[;&|]\s*|&&\s*|\|\|\s*)(?:git\s+(?:reset|rebase)\b|git\s+commit\s+--amend\b)"
    r"|/run/agent-secrets",
    re.IGNORECASE,
)
RISKY_CMD_PATTERN = re.compile(
    r"(?:^|[;&|]\s*|&&\s*|\|\|\s*)(?:sudo\s+|env\s+)?"
    r"(?:with-secrets|git\s+push|gh|ssh|scp|rsync|npm\s+publish|docker\s+push|fly|flyctl|vercel)\b"
)


def emit(event: str, payload: dict):
    sys.stdout.write(json.dumps({"event": event, event: payload}) + "\n")
    sys.stdout.flush()


def truncate(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def resolve_path(raw: str) -> Path:
    p = Path(raw)
    target = (p if p.is_absolute() else WORKSPACE / p).resolve()
    if str(target).startswith("/run/agent-secrets") or "agent-secrets" in target.parts:
        raise PermissionError("Access to /run/agent-secrets is denied. Use `with-secrets NAME -- command`.")
    return target


def check_site_write(target: Path, site_chat: bool):
    if site_chat:
        sites_dir = (WORKSPACE / "sites").resolve()
        if not target.is_relative_to(sites_dir):
            raise PermissionError("Site chat may only modify files inside sites/.")


# --- MCP client (Streamable HTTP JSON-RPC) ----------------------------------

def _parse_mcp_response(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("{"):
        return json.loads(raw)
    for line in raw.splitlines():
        if line.startswith("data:"):
            data = line[5:].strip()
            if data:
                return json.loads(data)
    raise RuntimeError(f"Unexpected MCP response: {raw[:200]}")


def _mcp_post(payload: dict, session_id: str | None = None, timeout: int = 30) -> tuple[dict | None, str | None]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    req = urllib.request.Request(
        MCP_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        new_sid = resp.headers.get("Mcp-Session-Id") or session_id
        body = resp.read().decode("utf-8", errors="replace").strip()
        return (_parse_mcp_response(body) if body else None), new_sid


def mcp_call(name: str, arguments: dict, timeout: int = 30):
    _, sid = _mcp_post({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "neural-agent-engine", "version": "1.0"},
        },
    })
    _mcp_post({"jsonrpc": "2.0", "method": "notifications/initialized"}, session_id=sid)
    resp, _ = _mcp_post(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        session_id=sid,
        timeout=timeout,
    )
    result = (resp or {}).get("result") or {}
    if "structuredContent" in result and isinstance(result["structuredContent"], dict):
        return result["structuredContent"]
    texts = [b.get("text", "") for b in result.get("content", []) if b.get("type") == "text"]
    joined = "\n".join(texts).strip()
    if joined.startswith("{"):
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            pass
    return joined


# --- System prompt assembly -------------------------------------------------

def list_skills_summary() -> str:
    skills_dir = WORKSPACE / ".agents" / "skills"
    if not skills_dir.is_dir():
        return ""
    lines = []
    for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
        text = skill_md.read_text(encoding="utf-8", errors="replace")
        name, desc = skill_md.parent.name, ""
        if text.startswith("---"):
            parts = text.split("---", 2)
            if len(parts) >= 3:
                for line in parts[1].splitlines():
                    if line.startswith("name:"):
                        name = line.split(":", 1)[1].strip()
                    elif line.startswith("description:"):
                        desc = line.split(":", 1)[1].strip()
        rel = skill_md.relative_to(WORKSPACE).as_posix()
        lines.append(f"- `{name}` (`{rel}`): {desc}")
    return "\n".join(lines)


def build_system_prompt(site_chat: bool, extra_system: str | None) -> str:
    if site_chat:
        return extra_system or "You are a helpful assistant."
    parts = []
    agents_md = WORKSPACE / "AGENTS.md"
    if agents_md.is_file():
        parts.append(agents_md.read_text(encoding="utf-8", errors="replace").strip())
    for name in ("instructions.md", "index.md"):
        mem = WORKSPACE / "memory" / name
        if mem.is_file():
            content = mem.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                parts.append(f"## memory/{name}\n{content}")
    skills = list_skills_summary()
    if skills:
        parts.append("## Available Skills\nRead the skill's `SKILL.md` with `read_file` when a task matches:\n" + skills)
    if extra_system:
        parts.append(extra_system.strip())
    return "\n\n".join(parts)


# --- Tool definitions & execution -------------------------------------------

def tool_schemas(site_chat: bool, allow_delegate: bool) -> list[dict]:
    base = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file in the workspace (optionally a 1-based line range).",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path relative to workspace or absolute."},
                        "start_line": {"type": "integer", "description": "Optional 1-based start line."},
                        "end_line": {"type": "integer", "description": "Optional 1-based inclusive end line."},
                    },
                    "required": ["path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Create or overwrite a file in the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": "Replace an exact substring in an existing file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "target": {"type": "string", "description": "Exact existing text to replace."},
                        "replacement": {"type": "string", "description": "Replacement text."},
                    },
                    "required": ["path", "target", "replacement"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files in a directory inside the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Directory path (default '.')."},
                        "pattern": {"type": "string", "description": "Optional glob pattern (e.g. '*.md')."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "grep_search",
                "description": "Search for a regex or text pattern across workspace files.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "path": {"type": "string", "description": "File or directory to search (default '.')."},
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "web_fetch",
                "description": "Fetch the text content of a public HTTP/HTTPS URL.",
                "parameters": {
                    "type": "object",
                    "properties": {"url": {"type": "string"}},
                    "required": ["url"],
                },
            },
        },
    ]
    if site_chat:
        return base

    base.append({
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "description": {"type": "string", "description": "Brief reason for the command."},
                },
                "required": ["command"],
            },
        },
    })
    if allow_delegate:
        base.extend([
            {
                "type": "function",
                "function": {
                    "name": "delegate_strong",
                    "description": "Hand heavy research, coding, site building, or planning to a stronger model.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "prompt": {"type": "string", "description": "Complete self-contained brief (goal, context, links, constraints)."},
                        },
                        "required": ["prompt"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "send_message",
                    "description": "Send the person a chat message immediately while still working.",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "set_followup",
                    "description": "Wake yourself up later once (give in_minutes or local 'YYYY-MM-DD HH:MM' at).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "prompt": {"type": "string"},
                            "in_minutes": {"type": "number"},
                            "at": {"type": "string"},
                            "model": {"type": "string", "enum": ["fast", "strong"]},
                        },
                        "required": ["prompt"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "create_schedule",
                    "description": "Run a prompt repeatedly on a local cron expression (e.g. '0 8 * * *').",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "cron": {"type": "string"},
                            "prompt": {"type": "string"},
                            "model": {"type": "string", "enum": ["fast", "strong"]},
                        },
                        "required": ["cron", "prompt"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_timers",
                    "description": "List pending follow-ups and cron schedules.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "cancel_timer",
                    "description": "Cancel a pending follow-up or schedule by ID.",
                    "parameters": {
                        "type": "object",
                        "properties": {"timer_id": {"type": "integer"}},
                        "required": ["timer_id"],
                    },
                },
            },
        ])
    return base


def exec_tool(name: str, args: dict, site_chat: bool, strong_model: str) -> str:
    try:
        if name == "read_file":
            p = resolve_path(args["path"])
            if not p.is_file():
                return f"error: file not found: {args['path']}"
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            start = max(1, int(args.get("start_line") or 1))
            end = int(args.get("end_line") or len(lines))
            selected = [f"{i}: {line}" for i, line in enumerate(lines[start - 1:end], start=start)]
            return truncate("\n".join(selected))

        if name == "write_file":
            p = resolve_path(args["path"])
            check_site_write(p, site_chat)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(args["content"], encoding="utf-8")
            return f"wrote {len(args['content'])} chars to {args['path']}"

        if name == "edit_file":
            p = resolve_path(args["path"])
            check_site_write(p, site_chat)
            if not p.is_file():
                return f"error: file not found: {args['path']}"
            text = p.read_text(encoding="utf-8", errors="replace")
            target = args["target"]
            if target not in text:
                return f"error: target text not found in {args['path']}"
            p.write_text(text.replace(target, args["replacement"], 1), encoding="utf-8")
            return f"edited {args['path']}"

        if name == "list_files":
            root = resolve_path(args.get("path") or ".")
            if not root.is_dir():
                return f"error: directory not found: {args.get('path')}"
            pattern = args.get("pattern") or "*"
            results = []
            for p in sorted(root.rglob(pattern)):
                if ".git" in p.parts:
                    continue
                if p.is_file():
                    try:
                        results.append(p.relative_to(WORKSPACE).as_posix())
                    except ValueError:
                        results.append(str(p))
                if len(results) >= 300:
                    results.append("... (truncated)")
                    break
            return "\n".join(results) or "(empty)"

        if name == "grep_search":
            root = resolve_path(args.get("path") or ".")
            rx = re.compile(args["query"], re.IGNORECASE)
            hits = []
            files = [root] if root.is_file() else sorted(p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts)
            for f in files:
                try:
                    lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
                except Exception:
                    continue
                for idx, line in enumerate(lines, 1):
                    if rx.search(line):
                        rel = f.relative_to(WORKSPACE).as_posix() if f.is_relative_to(WORKSPACE) else str(f)
                        hits.append(f"{rel}:{idx}: {line[:200]}")
                        if len(hits) >= 150:
                            return "\n".join(hits) + "\n... (truncated)"
            return "\n".join(hits) or "no matches"

        if name == "web_fetch":
            url = args["url"].strip()
            parsed = urllib.parse.urlparse(url)
            if parsed.scheme not in ("http", "https"):
                return "error: only http/https URLs are supported"
            req = urllib.request.Request(url, headers={"User-Agent": "neural-agent/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read(512 * 1024).decode("utf-8", errors="replace")
            raw = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
            text = re.sub(r"<[^>]+>", " ", raw)
            text = html_lib.unescape(re.sub(r"\s+", " ", text)).strip()
            return truncate(text)

        if site_chat:
            return f"error: tool {name} is disabled in site chat"

        if name == "run_command":
            cmd = args["command"]
            if DENY_CMD_PATTERN.search(cmd):
                return "error: command blocked by policy"
            if RISKY_CMD_PATTERN.search(cmd):
                decision = mcp_call(
                    "approve",
                    {
                        "tool_name": "run_command",
                        "input": {
                            "CommandLine": cmd,
                            **({"description": args["description"]} if args.get("description") else {}),
                        },
                    },
                    timeout=305,
                )
                if not isinstance(decision, dict) or decision.get("behavior") != "allow":
                    msg = decision.get("message") if isinstance(decision, dict) else "Denied."
                    return f"error: {msg}"
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=WORKSPACE,
                capture_output=True,
                text=True,
                timeout=300,
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode != 0:
                out = f"[exit {proc.returncode}]\n{out}"
            return truncate(out.strip() or "(no output)")

        if name == "delegate_strong":
            sub_msgs = [
                {"role": "system", "content": build_system_prompt(False, "You are a strong subagent handling a delegated task. Work thoroughly and return a clear summary.")},
                {"role": "user", "content": args["prompt"]},
            ]
            text, _ = run_completion_loop(
                model=strong_model,
                strong_model=strong_model,
                messages=sub_msgs,
                site_chat=False,
                allow_delegate=False,
                pending_user=None,
            )
            return text

        if name in ("send_message", "set_followup", "create_schedule", "list_timers", "cancel_timer"):
            res = mcp_call(name, args)
            return json.dumps(res) if isinstance(res, (dict, list)) else str(res)

        return f"error: unknown tool {name}"
    except Exception as error:
        return f"error: {error}"


# --- OpenAI Chat Completions loop -------------------------------------------

def _decode_json_objects(text: str) -> list[dict]:
    """Extract JSON dict objects from SSE `data:` lines or concatenated/NDJSON text."""
    objects: list[dict] = []
    if any(line.lstrip().startswith("data:") for line in text.splitlines()):
        for line in text.splitlines():
            stripped = line.lstrip()
            if not stripped.startswith("data:"):
                continue
            payload = stripped[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                objects.append(obj)
        return objects

    decoder = json.JSONDecoder()
    idx = 0
    length = len(text)
    while idx < length:
        while idx < length and text[idx].isspace():
            idx += 1
        if idx >= length:
            break
        try:
            obj, next_idx = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            break
        if isinstance(obj, dict):
            objects.append(obj)
        idx = next_idx
    return objects


def _merge_delta_chunks(objects: list[dict]) -> dict:
    """Merge OpenAI streaming `delta` chunks into a standard chat completion dict."""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls_by_idx: dict[int, dict] = {}
    usage: dict | None = None

    for obj in objects:
        if obj.get("usage"):
            usage = obj["usage"]
        choices = obj.get("choices") or []
        if not choices:
            continue
        delta = choices[0].get("delta")
        if not isinstance(delta, dict):
            continue
        if delta.get("content"):
            content_parts.append(delta["content"])
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        if reasoning:
            reasoning_parts.append(reasoning)
        for tc in delta.get("tool_calls") or []:
            tc_idx = tc.get("index", 0)
            entry = tool_calls_by_idx.setdefault(
                tc_idx,
                {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
            )
            if tc.get("id"):
                entry["id"] += tc["id"]
            if tc.get("type"):
                entry["type"] = tc["type"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                entry["function"]["name"] += fn["name"]
            if fn.get("arguments"):
                entry["function"]["arguments"] += fn["arguments"]

    message: dict = {"role": "assistant", "content": "".join(content_parts)}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls_by_idx:
        message["tool_calls"] = [tool_calls_by_idx[i] for i in sorted(tool_calls_by_idx)]

    result: dict = {"choices": [{"message": message}]}
    if usage is not None:
        result["usage"] = usage
    return result


def parse_chat_completion_response(raw: str) -> dict:
    """Parse an OpenAI-compatible `/chat/completions` HTTP response body.

    Handles single JSON objects as well as proxies that return concatenated JSON
    objects, NDJSON, SSE chunks, or trailing non-JSON data.
    """
    text = raw.strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        raise json.JSONDecodeError("Expected JSON object", text, 0)
    except json.JSONDecodeError as orig_err:
        objects = _decode_json_objects(text)
        if not objects:
            raise orig_err

    usage = next((obj["usage"] for obj in reversed(objects) if obj.get("usage")), None)
    for obj in objects:
        choices = obj.get("choices") or []
        if choices and isinstance(choices[0].get("message"), dict):
            if not obj.get("usage") and usage is not None:
                obj = {**obj, "usage": usage}
            return obj

    if any((obj.get("choices") or [{}])[0].get("delta") is not None for obj in objects if obj.get("choices")):
        return _merge_delta_chunks(objects)

    return objects[0]


def chat_completion(model: str, messages: list[dict], tools: list[dict]) -> dict:
    base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = {"model": model, "messages": messages, "stream": False}
    if tools:
        body["tools"] = tools
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            return parse_chat_completion_response(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"LLM API error {err.code}: {detail[:500]}") from err


def run_completion_loop(
    model: str,
    strong_model: str,
    messages: list[dict],
    site_chat: bool,
    allow_delegate: bool,
    pending_user: queue.Queue | None,
) -> tuple[str, dict]:
    tools = tool_schemas(site_chat, allow_delegate)
    usage_total = {"input_tokens": 0, "output_tokens": 0}

    for _ in range(MAX_TURNS_IN_LOOP):
        if pending_user is not None:
            while True:
                try:
                    steered = pending_user.get_nowait()
                except queue.Empty:
                    break
                if steered is None:
                    pending_user.put(None)
                    break
                messages.append({"role": "user", "content": steered})

        data = chat_completion(model, messages, tools)
        u = data.get("usage") or {}
        in_tok = int(u.get("prompt_tokens") or u.get("input_tokens") or 0)
        out_tok = int(u.get("completion_tokens") or u.get("output_tokens") or 0)
        usage_total["input_tokens"] += in_tok
        usage_total["output_tokens"] += out_tok
        if in_tok or out_tok:
            emit("step_update", {
                "step_type": "checkpoint",
                "state": "DONE",
                "usage": {"input_tokens": in_tok, "output_tokens": out_tok},
            })

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"Empty choices from API: {data}")
        msg = choices[0].get("message") or {}
        assistant_msg = {"role": "assistant", "content": msg.get("content") or ""}
        tool_calls = msg.get("tool_calls") or []
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls
        messages.append(assistant_msg)

        if not tool_calls:
            return (msg.get("content") or "").strip(), usage_total

        for call in tool_calls:
            fn = call.get("function") or {}
            tname = fn.get("name", "")
            raw_args = fn.get("arguments") or "{}"
            try:
                targs = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                targs = {}
            emit("step_update", {
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": tname,
                "tool_info": {"parameters": targs},
            })
            output = exec_tool(tname, targs, site_chat, strong_model)
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id") or str(uuid.uuid4()),
                "content": output,
            })

    return "Reached maximum tool steps for this turn.", usage_total


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--strong-model", default=None)
    parser.add_argument("--conversation", default=None)
    parser.add_argument("--site-chat", action="store_true")
    parser.add_argument("--system", default=None)
    parser.add_argument("--input-format", default="stream-json")
    parser.add_argument("--output-format", default="stream-json")
    args = parser.parse_args()

    strong_model = args.strong_model or args.model
    sessions_dir = Path.home() / "sessions"
    sessions_dir.mkdir(parents=True, exist_ok=True)

    system_prompt = build_system_prompt(args.site_chat, args.system)
    if args.conversation:
        session_file = sessions_dir / f"{args.conversation}.json"
        if not session_file.is_file():
            emit("result", {
                "conversation_id": args.conversation,
                "status": "ERROR",
                "response": "",
                "error": f"conversation {args.conversation} not found",
                "usage": {"input_tokens": 0, "output_tokens": 0},
            })
            return
        sid = args.conversation
        messages = json.loads(session_file.read_text(encoding="utf-8"))
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] = system_prompt
        else:
            messages.insert(0, {"role": "system", "content": system_prompt})
    else:
        sid = str(uuid.uuid4())
        session_file = sessions_dir / f"{sid}.json"
        messages = [{"role": "system", "content": system_prompt}]

    emit("init", {"conversation_id": sid, "cwd": str(WORKSPACE), "model": args.model})

    turn_trigger = queue.Queue()

    def read_stdin():
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if obj.get("event") == "user":
                content = (obj.get("message") or {}).get("content", "")
                if isinstance(content, list):
                    content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
                turn_trigger.put(content)
        turn_trigger.put(None)

    threading.Thread(target=read_stdin, daemon=True).start()

    total_usage = {"input_tokens": 0, "output_tokens": 0}
    while True:
        first = turn_trigger.get()
        if first is None:
            break
        messages.append({"role": "user", "content": first})

        try:
            reply, usage = run_completion_loop(
                model=args.model,
                strong_model=strong_model,
                messages=messages,
                site_chat=args.site_chat,
                allow_delegate=True,
                pending_user=turn_trigger,
            )
            total_usage["input_tokens"] += usage["input_tokens"]
            total_usage["output_tokens"] += usage["output_tokens"]
            session_file.write_text(json.dumps(messages), encoding="utf-8")
            emit("result", {
                "conversation_id": sid,
                "status": "SUCCESS",
                "response": reply,
                "usage": total_usage,
            })
        except Exception as error:
            emit("result", {
                "conversation_id": sid,
                "status": "ERROR",
                "response": "",
                "error": str(error),
                "usage": total_usage,
            })
            break


if __name__ == "__main__":
    main()
