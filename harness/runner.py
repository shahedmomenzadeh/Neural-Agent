"""The runner: the only place the agent engine runs. In Docker it has its
own container, with the workspace and the agent's home, and nothing else: no
database, no Telegram token, no keys of yours.

The worker connects, sends engine arguments as one JSON line, and from then on
the connection is the engine's stdin and stdout.

    uv run python -m harness.runner
"""
import json
import os
import socketserver
import subprocess
import sys
import threading

from harness.agent import WORKSPACE, agent_env, prepare_home, resolve_model

HOST = os.environ.get("RUNNER_HOST", "127.0.0.1")  # 0.0.0.0 in Docker (compose network only)


def _resolve_model_args(args: list[str]) -> list[str]:
    """Resolve logical model tiers ('fast'/'strong') inside the runner container."""
    resolved = list(args)
    for i, arg in enumerate(resolved):
        if arg in ("--model", "--strong-model") and i + 1 < len(resolved):
            resolved[i + 1] = resolve_model(resolved[i + 1])
        elif arg.startswith(("--model=", "--strong-model=")):
            flag, val = arg.split("=", 1)
            resolved[i] = f"{flag}={resolve_model(val)}"
    return resolved


class Run(socketserver.StreamRequestHandler):
    def handle(self):
        payload = json.loads(self.rfile.readline())
        if isinstance(payload, dict):
            args, extra_env = payload.get("args", []), payload.get("env")
        else:
            args, extra_env = payload, None
        prepare_home()
        proc = subprocess.Popen(
            [sys.executable, "-m", "harness.engine", *_resolve_model_args(args)],
            cwd=WORKSPACE,
            env=agent_env(extra_env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        print(f"runner: engine started (pid {proc.pid})")

        def to_engine():  # worker -> engine, until the worker closes its side
            for line in self.rfile:
                proc.stdin.write(line)
                proc.stdin.flush()
            proc.stdin.close()
        threading.Thread(target=to_engine, daemon=True).start()

        try:
            for line in proc.stdout:  # engine -> worker
                self.wfile.write(line)
        finally:
            proc.kill()  # the worker hung up (timeout) or engine finished: make sure it's gone
            print(f"runner: engine finished (exit {proc.wait()})")


socketserver.ThreadingTCPServer.allow_reuse_address = True
print(f"runner: waiting for the worker on {HOST}:9000")
socketserver.ThreadingTCPServer((HOST, 9000), Run).serve_forever()
