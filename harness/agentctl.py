"""agentctl -- inspect and drive the harness from outside.

Everything here is a thin wrapper over SQL. That is the point: the harness has
no hidden state, so an operator can see and change anything with one CLI.
"""
import argparse
import json
import sys
from datetime import datetime, timedelta, timezone

from . import config, cronlite, db


def c_init(args, conn):
    db.init()
    print(f"schema ready at {config.DB_PATH}")


def c_send(args, conn):
    text = " ".join(args.text)
    task_id = db.push_inbox(conn, args.source, text, external_id=args.external_id)
    print(f"queued task #{task_id}")


def c_status(args, conn):
    print(f"db:     {config.DB_PATH}")
    print(f"engine: {config.ENGINE}")
    for table, col in (("inbox", "status"), ("outbox", "status"),
                       ("timers", "status"), ("approvals", "status")):
        counts = conn.execute(
            f"SELECT {col}, COUNT(*) n FROM {table} GROUP BY {col}"
        ).fetchall()
        summary = ", ".join(f"{r[col]}={r['n']}" for r in counts) or "empty"
        print(f"{table:<11} {summary}")
    n = conn.execute("SELECT COUNT(*) n FROM conversations").fetchone()["n"]
    print(f"{'conversations':<11} {n} turns logged")


def c_watch(args, conn):
    import time
    print("watching outbox (ctrl-c to stop)")
    seen = conn.execute("SELECT IFNULL(MAX(id),0) m FROM outbox").fetchone()["m"]
    try:
        while True:
            rows = conn.execute(
                "SELECT * FROM outbox WHERE id > ? ORDER BY id", (seen,)
            ).fetchall()
            for r in rows:
                seen = r["id"]
                tag = "APPROVAL" if r["kind"] == "approval_request" else "agent"
                print(f"\n[{r['created_at']}] {tag} -> {r['target']}\n{r['text']}")
                if r["kind"] == "approval_request":
                    aid = json.loads(r["payload"] or "{}").get("approval_id")
                    print(f"  decide with: agentctl approve {aid}  |  agentctl deny {aid}")
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nstopped watching")


def c_decide(args, conn):
    status = "approved" if args.cmd == "approve" else "denied"
    if db.decide_approval(conn, args.id, status, decided_by="agentctl"):
        print(f"#{args.id} {status}")
    else:
        print(f"#{args.id} is not pending", file=sys.stderr)
        sys.exit(1)


def c_pending(args, conn):
    rows = db.pending_approvals(conn)
    if not rows:
        print("no pending approvals")
        return
    for r in rows:
        print(f"#{r['id']}  {r['tool_name']}  (asked {r['created_at']})")
        if r["tool_input"]:
            print(f"    {r['tool_input'][:300]}")
        if r["reason"]:
            print(f"    reason: {r['reason']}")


def c_timers(args, conn):
    rows = conn.execute("SELECT * FROM timers ORDER BY id").fetchall()
    if not rows:
        print("no timers")
        return
    for r in rows:
        when = f"cron {r['cron']}" if r["cron"] else f"at {r['fire_at']}"
        print(f"#{r['id']:<4} {r['status']:<10} {when:<34} {r['note'][:50]}")


def c_timer_add(args, conn):
    fire_at = None
    if args.in_minutes:
        fire_at = (datetime.now(timezone.utc) + timedelta(minutes=args.in_minutes)) \
            .replace(microsecond=0).isoformat()
    elif not args.cron:
        print("give --in-minutes or --cron", file=sys.stderr)
        sys.exit(1)
    if args.cron and not cronlite.is_valid(args.cron):
        print(f"invalid cron: {args.cron}", file=sys.stderr)
        sys.exit(1)
    tid = db.add_timer(conn, " ".join(args.note), fire_at=fire_at, cron=args.cron,
                       source=args.source, external_id=args.external_id)
    print(f"timer #{tid} armed")


def c_cancel_timer(args, conn):
    print(f"timer #{args.id} cancelled" if db.cancel_timer(conn, args.id)
          else f"no armed timer #{args.id}")


def c_dream(args, conn):
    """Arm the nightly memory-consolidation pass."""
    note = (
        "Nightly memory consolidation. Read every file in memory/, then: merge "
        "duplicates, delete anything that turned out to be wrong or stale, and "
        "tighten the wording. Keep durable facts about the user; drop one-off "
        "chatter. Rewrite the files in place, then use 'say' to report in one "
        "sentence what changed. Do not ask questions -- nobody is awake."
    )
    tid = db.add_timer(conn, note, cron=args.cron, source=args.source,
                       external_id=args.external_id)
    print(f"dream armed as timer #{tid} (cron {args.cron})")


def c_history(args, conn):
    rows = conn.execute(
        "SELECT * FROM conversations ORDER BY id DESC LIMIT ?", (args.limit,)
    ).fetchall()
    for r in reversed(rows):
        print(f"[{r['created_at']}] {r['role']}: {r['text'][:200]}")


def c_reset(args, conn):
    if not args.yes:
        print("refusing without --yes", file=sys.stderr)
        sys.exit(1)
    for t in ("inbox", "outbox", "timers", "approvals", "conversations", "sessions"):
        conn.execute(f"DELETE FROM {t}")
    print("all queues cleared")


def main(argv=None):
    p = argparse.ArgumentParser(prog="agentctl",
                                description="control the always-on harness")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create the schema")
    sub.add_parser("status", help="queue counts at a glance")
    sub.add_parser("watch", help="tail the outbox")
    sub.add_parser("pending", help="list pending approvals")
    sub.add_parser("timers", help="list all timers")

    s = sub.add_parser("send", help="put a message in the inbox")
    s.add_argument("text", nargs="+")
    s.add_argument("--source", default="console")
    s.add_argument("--external-id", default=None)

    for name in ("approve", "deny"):
        s = sub.add_parser(name, help=f"{name} a pending approval")
        s.add_argument("id", type=int)

    s = sub.add_parser("timer-add", help="arm a timer by hand")
    s.add_argument("note", nargs="+")
    s.add_argument("--in-minutes", type=float)
    s.add_argument("--cron")
    s.add_argument("--source", default="console")
    s.add_argument("--external-id", default=None)

    s = sub.add_parser("cancel-timer", help="cancel an armed timer")
    s.add_argument("id", type=int)

    s = sub.add_parser("dream", help="arm nightly memory consolidation")
    s.add_argument("--cron", default="0 3 * * *")
    s.add_argument("--source", default="console")
    s.add_argument("--external-id", default=None)

    s = sub.add_parser("history", help="print recent conversation turns")
    s.add_argument("--limit", type=int, default=20)

    s = sub.add_parser("reset", help="clear every queue")
    s.add_argument("--yes", action="store_true")

    args = p.parse_args(argv)
    db.init()
    conn = db.connect()
    try:
        {
            "init": c_init, "send": c_send, "status": c_status, "watch": c_watch,
            "approve": c_decide, "deny": c_decide, "pending": c_pending,
            "timers": c_timers, "timer-add": c_timer_add,
            "cancel-timer": c_cancel_timer, "dream": c_dream,
            "history": c_history, "reset": c_reset,
        }[args.cmd](args, conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
