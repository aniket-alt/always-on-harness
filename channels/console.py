"""Console channel: an interactive terminal chat over the same queues.

A channel's whole job is to move rows: stdin -> inbox, outbox -> screen.
It holds no agent logic, which is why adding Telegram later costs ~150 lines
and changes nothing else.
"""
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness import config, db  # noqa: E402

TARGET = "console"
_running = True

BOLD, DIM, YEL, GRN, RED, RST = (
    "\033[1m", "\033[2m", "\033[33m", "\033[32m", "\033[31m", "\033[0m"
)

HELP = f"""{DIM}commands:
  /approve <id>   approve a pending request
  /deny <id>      deny it
  /pending        list pending approvals
  /timers         list armed timers
  /quit           exit (the harness keeps running)
anything else is sent to the agent.{RST}"""


def drain(conn) -> None:
    """Print anything the agent has queued for us."""
    for row in db.pending_outbox(conn, TARGET):
        if row["kind"] == "approval_request":
            payload = json.loads(row["payload"] or "{}")
            aid = payload.get("approval_id")
            print(f"\n{YEL}{BOLD}>> {row['text']}{RST}")
            print(f"{YEL}   /approve {aid}   or   /deny {aid}{RST}\n> ", end="", flush=True)
        else:
            print(f"\n{GRN}{BOLD}agent:{RST} {row['text']}\n> ", end="", flush=True)
        db.mark_sent(conn, row["id"])


def reader_loop() -> None:
    conn = db.connect()
    try:
        while _running:
            try:
                drain(conn)
            except Exception as exc:
                print(f"\n{RED}[console] drain error: {exc!r}{RST}", flush=True)
            time.sleep(0.5)
    finally:
        conn.close()


def handle_command(conn, line: str) -> bool:
    """Returns True if the line was a command (and so must not reach the agent)."""
    parts = line.split()
    cmd = parts[0].lower()

    if cmd in ("/quit", "/exit"):
        raise KeyboardInterrupt

    if cmd == "/help":
        print(HELP)
        return True

    if cmd in ("/approve", "/deny"):
        if len(parts) < 2 or not parts[1].isdigit():
            print(f"{RED}usage: {cmd} <approval-id>{RST}")
            return True
        status = "approved" if cmd == "/approve" else "denied"
        if db.decide_approval(conn, int(parts[1]), status, decided_by="console"):
            print(f"{GRN}#{parts[1]} {status}.{RST} The agent will continue.")
        else:
            print(f"{RED}#{parts[1]} is not pending.{RST}")
        return True

    if cmd == "/pending":
        rows = db.pending_approvals(conn)
        print(f"{DIM}no pending approvals{RST}" if not rows else "")
        for r in rows:
            print(f"  #{r['id']} {r['tool_name']} {DIM}({r['created_at']}){RST}")
        return True

    if cmd == "/timers":
        rows = db.armed_timers(conn)
        print(f"{DIM}no armed timers{RST}" if not rows else "")
        for r in rows:
            when = f"cron {r['cron']}" if r["cron"] else f"at {r['fire_at']}"
            print(f"  #{r['id']} {when} -- {r['note'][:60]}")
        return True

    print(f"{RED}unknown command {cmd}{RST}")
    return True


def main() -> None:
    global _running
    db.init()
    conn = db.connect()
    threading.Thread(target=reader_loop, daemon=True).start()

    print(f"{BOLD}always-on harness :: console channel{RST}")
    print(HELP)
    try:
        while True:
            line = input("> ").strip()
            if not line:
                continue
            if line.startswith("/"):
                handle_command(conn, line)
                continue
            task_id = db.push_inbox(conn, TARGET, line)
            print(f"{DIM}queued as task #{task_id}{RST}")
    except (KeyboardInterrupt, EOFError):
        print("\nbye")
    finally:
        _running = False
        conn.close()


if __name__ == "__main__":
    main()
