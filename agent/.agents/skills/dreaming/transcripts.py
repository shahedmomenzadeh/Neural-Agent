"""Read your past conversations from history/ (written by the harness).

    python3 .agents/skills/dreaming/transcripts.py messages SINCE
    python3 .agents/skills/dreaming/transcripts.py context REF [N]

SINCE is an ISO UTC time like 2026-11-26T08:00:00Z. REF is what `messages`
prints in front of each message (YYYY-MM-DD:index). Only conversation text is
shown: tool calls and tool results are left out on purpose.
"""
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HISTORY = Path(os.environ.get("AGENT_HISTORY_DIR", Path(__file__).resolve().parents[3] / "history"))
HEADER = re.compile(r"^## (\d{2}:\d{2}) · (.+)$", re.MULTILINE)


def parse_day(path):
    """Parse one YYYY-MM-DD.md file into [(idx, where, local_dt, person_text, agent_text)]."""
    day = path.stem
    text = path.read_text(encoding="utf-8", errors="replace")
    matches = list(HEADER.finditer(text))
    entries = []
    for idx, m in enumerate(matches):
        hhmm, where = m.group(1), m.group(2).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        body = text[start:end].strip()

        you_marker = "**You:**"
        agent_marker = "\n\n**Agent:**"
        person, agent = "", ""
        if you_marker in body:
            after_you = body.split(you_marker, 1)[1]
            if agent_marker in after_you:
                person, agent = after_you.split(agent_marker, 1)
            else:
                person = after_you
        try:
            dt = datetime.strptime(f"{day} {hhmm}", "%Y-%m-%d %H:%M").astimezone()
        except ValueError:
            continue
        entries.append((idx, where, dt, person.strip(), agent.strip()))
    return entries


def parse_since(since_str):
    raw = since_str.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().replace(second=0, microsecond=0)


def show(ref, who, dt, text, limit=None):
    text = text if limit is None or len(text) <= limit else text[:limit] + " …"
    print(f"[{ref}] {dt:%Y-%m-%d %H:%M} {who}: " + text.replace("\n", "\n    "))


def main():
    if len(sys.argv) < 3:
        print(__doc__)
        return
    command, args = sys.argv[1], sys.argv[2:]
    if command == "messages":
        since_local = parse_since(args[0])
        if not HISTORY.is_dir():
            return
        for path in sorted(HISTORY.glob("????-??-??.md")):
            for idx, where, dt, person, _ in parse_day(path):
                if where.startswith("site chat:"):
                    continue
                if dt >= since_local and person:
                    show(f"{path.stem}:{idx}", "person", dt, person)
    elif command == "context":
        day, idx_str = args[0].split(":")
        target = int(idx_str)
        around = int(args[1]) if len(args) > 1 else 3
        path = HISTORY / f"{day}.md"
        if not path.is_file():
            return
        entries = parse_day(path)
        pos = next((i for i, e in enumerate(entries) if e[0] == target), None)
        if pos is None:
            return
        for idx, _, dt, person, agent in entries[max(0, pos - around):pos + around + 1]:
            if person:
                show(f"{day}:{idx}", "person", dt, person, limit=600)
            if agent:
                show(f"{day}:{idx}", "agent", dt, agent, limit=600)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
