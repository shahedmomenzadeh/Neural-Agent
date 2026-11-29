# Set up your own always-on agent

You'll end up with a personal AI assistant that you message on Telegram. It
runs all the time on your computer or on a small server, remembers what you tell it,
can build private web pages for you, and backs itself up to your GitHub.
Only you can reach it.

It takes about 20 minutes. You don't need to know how to code: you'll copy a
few commands and paste a few keys.

## Before you start: the accounts

| | What for | Cost |
|---|---|---|
| **OpenAI-compatible API** (OpenAI, OpenRouter, Gemini, DeepSeek, Ollama, etc.) | the brain | your API key / provider |
| **Telegram** on your phone | how you talk to it | free |
| **GitHub** | backups (optional, can be done later) | free |
| **A server** (only if it should run when your computer is off) | see Option B | a few dollars a month |

## Option A: run it on your computer

Works on macOS, Linux and Windows.

1. **Install Docker Desktop** from https://www.docker.com/products/docker-desktop/
   and open it (wait until it says it's running). On Linux you can install
   Docker Engine instead: `curl -fsSL https://get.docker.com | sh`, then
   `sudo usermod -aG docker $USER` and log out and back in.
2. **Open a terminal.** macOS: the Terminal app. Linux: your usual terminal.
   Windows: install WSL once (in PowerShell: `wsl --install`, then restart),
   open **Ubuntu** from the Start menu, and in Docker Desktop's settings turn
   on Resources, WSL integration, Ubuntu. Run everything below in Ubuntu.
3. **Download the agent.** Paste:

       git clone https://github.com/shahedmomenzadeh/Neural-Agent.git
       cd Neural-Agent

   (If it says `git` isn't installed: on macOS, click Install when asked and
   paste the lines again; on Linux or WSL, run `sudo apt install -y git` first.)
4. **Run setup:**

       ./setup

   Prefer clicking to typing? Run `./setup --web` and open
   http://localhost:8090 instead. Same steps.

The agent runs while your computer is awake and Docker is running.

## Option B: run it on a server (always on)

1. **Rent a server.** Any cloud provider that offers Linux servers (often
   called a VPS) works. Pick **Ubuntu 24.04**, at least **2 GB of RAM**, and a
   location close to you. Note the server's IP address and how to log in as
   `root` (with your SSH key, or the password the provider gives you).
2. **Log in** from your laptop's terminal. The `-L` part makes setup's web page
   and the GitHub step open in your laptop's browser:

       ssh -L 8090:localhost:8090 root@<SERVER-IP>

3. **Install Docker and download the agent:**

       curl -fsSL https://get.docker.com | sh
       git clone https://github.com/shahedmomenzadeh/Neural-Agent.git
       cd Neural-Agent

4. **Run setup:**

       ./setup

   (or `./setup --web` and open http://localhost:8090 on your laptop).

## What setup asks you

Each answer is checked right away, so a typo can't slip through.

1. **LLM Provider (OpenAI-compatible API).** Enter your `OPENAI_BASE_URL`
   (e.g. `https://api.openai.com/v1`, `https://openrouter.ai/api/v1`, or
   `https://generativelanguage.googleapis.com/v1beta/openai`), your API key,
   a `FAST_MODEL` for chat, and an optional `STRONG_MODEL` for heavy tasks.
   Setup tests the connection immediately.
2. **Telegram.** On Telegram, open **@BotFather**, send `/newbot`, choose a
   name and a username ending in `bot`. Paste the token it gives you. Then
   send your new bot a message ("hi"): setup spots it, and from then on your
   agent answers only you.
3. **Timezone.** Already guessed, just confirm (e.g. `America/New_York`).
4. **GitHub backups** (optional, you can skip and run `./setup` again later):
   - Create two **private, empty** repos (don't tick "Add a README"):
     `agent-workspace` (the agent's files) and `agent-history` (your
     conversations). Setup's page has links that fill in the form for you.
   - Click **Create GitHub App** on setup's page. GitHub shows the app with
     everything filled in: click **Create GitHub App**.
   - GitHub asks where to install it: choose **Only select repositories**
     and pick exactly those two repos. Click **Install**.

   The app can read and write code in those two repos only. It can't see
   your other repos, create or delete repos, or rewrite history.

When setup finishes, it prints your agent's local links:

    ✓ Your agent is running.
      Chat:        your Telegram bot (say hi!)
      Your pages:  http://127.0.0.1:8080
      Secrets:     http://127.0.0.1:8081

## First things to try

- Say **hi** to your bot. You'll see 👀, then an answer.
- "Remind me to call mom in 10 minutes."
- "Every morning at 8, send me the weather where I live."
- "Make me a page comparing three budget laptops." You get a link, and
  the page has a chat button for questions and changes.
- Send it a photo or a PDF with a question.
- Anything that acts as you outside (pushing code, deploying) asks first, with
  Approve and Deny buttons.

## Good to know

- **Change anything:** run `./setup` again. It keeps what's set unless you
  replace it.
- **Stop / start:** `docker compose down` / `docker compose up -d` (in the
  `Neural-Agent` folder).
- **Something's off:** `docker compose logs -f worker` shows what the agent is
  doing; `docker compose logs telegram` shows the chat side.
- **Give it an API key** (say, to read your Fly logs): it asks you, with a link
  to your secrets page.
- **Cut off GitHub:** on GitHub, Settings, Applications, uninstall the app.
