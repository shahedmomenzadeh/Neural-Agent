"""Set up your agent: a few questions, checked as you go, then .env is written.

    ./setup            the questions, here in the terminal
    ./setup --web      the same, as a page (./setup prints the link)

`./setup` runs this inside Docker (so you need nothing else installed), then
starts everything. Run it again any time to change something: what's already
set is kept unless you replace it.
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from harness import github
from harness.engine import parse_chat_completion_response

PROJECT = Path("/project")       # the folder with compose.yaml, mounted in by ./setup
ENV = PROJECT / ".env"
BROWSER_PORT = os.environ.get("SETUP_PORT", "8090")  # ./setup picks a free one
TUNNEL_HINT = f"(On a server: log in with  ssh -L {BROWSER_PORT}:localhost:{BROWSER_PORT} ...  so that link works.)"


# --- .env --------------------------------------------------------------------

def read_env():
    values = {}
    if ENV.exists():
        for line in ENV.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip()
    return values


def write_env(updates):
    """Change some lines of .env, keep the rest. An empty string removes a key."""
    values = read_env()
    for key, value in updates.items():
        if value == "":
            values.pop(key, None)
        elif value is not None:
            values[key] = value
    ENV.write_text("# Written by ./setup. Run it again to change anything.\n"
                   + "".join(f"{key}={value}\n" for key, value in values.items()))
    ENV.chmod(0o600)  # tokens: only you can read it


# --- the checks ----------------------------------------------------------------

def check_llm(base_url, api_key, model):
    """Does this OpenAI-compatible endpoint + key + model respond? One tiny call to find out."""
    url = (base_url or "https://api.openai.com/v1").rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with just the word OK."}],
        "max_tokens": 16,
        "stream": False,
    }
    request = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = parse_chat_completion_response(response.read().decode("utf-8", errors="replace"))
        choices = data.get("choices") or []
        msg = (choices[0].get("message") or {}) if choices else {}
        content = msg.get("content") or msg.get("reasoning_content") or msg.get("reasoning") or ""
        if content.strip():
            return True, ""
        return False, "Model returned an empty response."
    except Exception as error:
        return False, str(error)


def telegram(token, method, **params):
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}",
                                     data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=40) as response:
        return json.load(response)["result"]


def check_telegram(token):
    """The bot's @name if the token works, else None."""
    try:
        return "@" + telegram(token, "getMe")["username"]
    except Exception:
        return None


def find_chat(token, seconds=180):
    """Wait for the person to message their bot, and return their chat id."""
    offset, deadline = 0, time.time() + seconds
    while time.time() < deadline:
        for update in telegram(token, "getUpdates", offset=offset, timeout=20):
            offset = update["update_id"] + 1
            chat = (update.get("message") or {}).get("chat", {})
            if chat.get("type") == "private":
                telegram(token, "getUpdates", offset=offset, timeout=0)  # mark it read
                telegram(token, "sendMessage", chat_id=chat["id"],
                         text="✅ Found you. Your agent will talk to you here.")
                return chat["id"]
    return None


def check_timezone(name):
    return (Path("/usr/share/zoneinfo") / name).is_file()


def prepare_folders():
    """On a server everything belongs to root, but the agent's services run as
    an ordinary user (uid 1000): give it its own folders."""
    for name in ["agent", "agent/sites", "agent/uploads"]:
        folder = PROJECT / name
        folder.mkdir(exist_ok=True)
        if folder.stat().st_uid == 0:
            subprocess.run(["chown", "-R", "1000:1000", str(folder)])


# --- the terminal version -----------------------------------------------------

def ask(question, default=""):
    answer = input(f"{question}{f' [{default}]' if default else ''}: ").strip()
    return answer or default


def keep(name, current):
    """Already set? Then ask whether to keep it."""
    if not current:
        return False
    return ask(f"{name} is already set. Keep it? (Y/n)", "y").lower().startswith("y")


def step(number, title):
    print(f"\n── {number}/4  {title} " + "─" * (50 - len(title)))


def cli():
    env, new = read_env(), {}
    print("Let's set up your agent. Four steps, about 10 minutes.")

    step(1, "LLM provider (OpenAI-compatible API)")
    if not keep("Your LLM configuration", env.get("FAST_MODEL") and env.get("OPENAI_BASE_URL")):
        print("Works with any OpenAI-compatible API (OpenAI, OpenRouter, Gemini, DeepSeek, Ollama, etc.).\n")
        while True:
            base_url = ask("Base URL", env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
            api_key = ask("API key (leave blank only if your server needs none)")
            fast_model = ask("Fast model ID", env.get("FAST_MODEL") or "gpt-4o-mini")
            strong_model = ask("Strong model ID (optional, for heavy tasks)", env.get("STRONG_MODEL") or fast_model)
            print("Checking connection...")
            ok, err = check_llm(base_url, api_key, fast_model)
            if ok and strong_model != fast_model:
                ok, err = check_llm(base_url, api_key, strong_model)
            if ok:
                print("✓ LLM connection works.")
                new["OPENAI_BASE_URL"] = base_url
                new["OPENAI_API_KEY"] = api_key
                new["FAST_MODEL"] = fast_model
                new["STRONG_MODEL"] = "" if strong_model == fast_model else strong_model
                break
            print(f"✗ Connection check failed: {err}")

    step(2, "Telegram")
    if not keep("Your Telegram bot", env.get("TELEGRAM_BOT_TOKEN")):
        print("On Telegram, open @BotFather, send /newbot, and pick a name and a username.\n"
              "It replies with a token like 123456:ABC-...")
        while True:
            token = ask("Paste the bot token")
            bot = check_telegram(token)
            if bot:
                print(f"✓ Your bot is {bot}.")
                new["TELEGRAM_BOT_TOKEN"] = token
                break
            print("✗ Telegram doesn't know that token. Copy it again from BotFather.")
        print(f"\nNow open {bot} on Telegram and send it any message (\"hi\")...")
        chat = find_chat(token)
        if chat:
            print("✓ Found you: only you can talk to your agent.")
            new["TELEGRAM_CHAT_ID"] = str(chat)
        else:
            print("✗ No message came. Run ./setup again when you're ready.")
            return False

    step(3, "Your timezone")
    zone = ask("Your timezone, for reminders like \"at 6pm\"", env.get("TZ") or os.environ.get("HOST_TZ", "UTC"))
    while not check_timezone(zone):
        zone = ask("✗ Unknown timezone. Use a name like America/New_York or Asia/Tokyo")
    new["TZ"] = zone

    step(4, "GitHub backups")
    if github.load_app() and ask("GitHub is already connected. Keep it? (Y/n)", "y").lower().startswith("y"):
        pass
    elif ask("Back up your agent to GitHub? You can do it later. (Y/n)", "y").lower().startswith("y"):
        print(f"Open {github.SETUP_URL}/github in your browser and follow the page.\n" + TUNNEL_HINT)
        github.serve()  # returns once the app is installed
        print("✓ GitHub connected.")

    write_env(new)
    prepare_folders()
    print("\n✓ Saved. Starting your agent...")
    return True


# --- the web version ----------------------------------------------------------
# The same steps as a page. Each check is a small JSON call; "Finish" writes .env.

PAGE = (Path(__file__).parent / "wizard.html").read_text()


class Wizard(github.Setup):  # the GitHub app pages (/github, /created, /installed) come with it
    def do_GET(self):
        if self.path == "/":
            env = read_env()
            state = {"llm": bool(env.get("FAST_MODEL")),
                     "base_url": env.get("OPENAI_BASE_URL", "https://api.openai.com/v1"),
                     "fast_model": env.get("FAST_MODEL", "gpt-4o-mini"),
                     "strong_model": env.get("STRONG_MODEL", ""),
                     "telegram": bool(env.get("TELEGRAM_CHAT_ID")),
                     "tz": env.get("TZ") or os.environ.get("HOST_TZ", ""),
                     "github": bool(github.load_app())}
            page = PAGE.replace("/*STATE*/{}", json.dumps(state)).replace("<!--APP_FORM-->", github.APP_FORM)
            return self.reply(200, page)
        if self.path == "/github/status":  # the page asks when you come back from GitHub's tab
            return self.reply(200, json.dumps({"ok": bool(github.load_app())}))
        super().do_GET()

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        value = body.get("value", "").strip()
        if self.path == "/check/llm":
            base_url = (body.get("base_url") or "https://api.openai.com/v1").strip().rstrip("/")
            api_key = (body.get("api_key") or "").strip()
            fast_model = (body.get("fast_model") or "").strip()
            strong_model = (body.get("strong_model") or "").strip()
            if not fast_model:
                answer = {"ok": False, "error": "Enter a fast model ID."}
            else:
                ok, err = check_llm(base_url, api_key, fast_model)
                if ok and strong_model and strong_model != fast_model:
                    ok, err = check_llm(base_url, api_key, strong_model)
                if ok:
                    self.pending["OPENAI_BASE_URL"] = base_url
                    self.pending["OPENAI_API_KEY"] = api_key
                    self.pending["FAST_MODEL"] = fast_model
                    self.pending["STRONG_MODEL"] = "" if strong_model == fast_model else strong_model
                answer = {"ok": ok, "error": err}
        elif self.path == "/check/telegram":
            bot = check_telegram(value)
            self.pending["TELEGRAM_BOT_TOKEN"] = value if bot else None
            answer = {"ok": bool(bot), "bot": bot}
        elif self.path == "/check/chat":
            token = self.pending.get("TELEGRAM_BOT_TOKEN") or read_env().get("TELEGRAM_BOT_TOKEN")
            chat = find_chat(token, seconds=60)
            self.pending["TELEGRAM_CHAT_ID"] = str(chat) if chat else None
            answer = {"ok": bool(chat)}
        elif self.path == "/check/tz":
            ok = check_timezone(value)
            self.pending["TZ"] = value if ok else None
            answer = {"ok": ok}
        elif self.path == "/finish":
            write_env(self.pending)
            prepare_folders()
            answer = {"ok": True}
        else:
            return self.send_error(404)
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)
        if self.path == "/finish":  # saved: stop the page so ./setup can start the agent
            threading.Thread(target=self.server.shutdown).start()

    pending = {}  # checked values, written to .env on Finish

    def log_message(self, *args):
        pass  # keep the terminal quiet


def web():
    server = http.server.ThreadingHTTPServer((os.environ.get("SETUP_HOST", "127.0.0.1"), github.PORT), Wizard)
    server.wizard = True
    print(f"Open {github.SETUP_URL} in your browser.\n" + TUNNEL_HINT)
    server.serve_forever()  # until Finish
    print("✓ Saved. Starting your agent...")
    return True


if __name__ == "__main__":
    if sys.argv[1:2] == ["--urls"]:  # ./setup, once Tailscale is up: the agent's addresses
        write_env({"SITES_URL": sys.argv[2], "SECRETS_URL": sys.argv[2] + ":8443"})
    else:
        sys.exit(0 if (web() if "--web" in sys.argv else cli()) else 1)
