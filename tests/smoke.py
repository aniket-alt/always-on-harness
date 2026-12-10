"""End-to-end smoke test for the harness.

Exercises the whole loop with the mock engine -- which is a real MCP client
against the real MCP server -- so a pass means the queue, the batching, the
scheduler, the permission gate and the protocol all work. Only the reasoning
is faked.

Run:  python3 tests/smoke.py
"""
import os
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# Config is read at import time, so the environment must be set up first.
TMP = Path(tempfile.mkdtemp(prefix="harness-smoke-"))
os.environ["HARNESS_DB"] = str(TMP / "harness.db")
os.environ["HARNESS_AGENT_DIR"] = str(TMP / "agent")
os.environ["HARNESS_ENGINE"] = "mock"
os.environ["HARNESS_BATCH_WINDOW"] = "0.2"
os.environ["HARNESS_APPROVAL_TIMEOUT"] = "30"

from harness import config, db, scheduler, worker          # noqa: E402
from harness.engine import get_engine                      # noqa: E402

PASS, FAIL = "\033[32mPASS\033[0m", "\033[31mFAIL\033[0m"
_failures = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global _failures
    print(f"  {PASS if condition else FAIL}  {label}")
    if not condition:
        _failures += 1
        if detail:
            print(f"        {detail}")


def outbox_texts(conn) -> list[str]:
    return [r["text"] for r in
            conn.execute("SELECT text FROM outbox ORDER BY id").fetchall()]


def main() -> int:
    print(f"\nworkspace: {TMP}\n")
    db.init()
    conn = db.connect()
    engine = get_engine()

    # ---------------------------------------------------------------- 1. inbox
    print("1. inbox -> worker -> outbox")
    db.push_inbox(conn, "console", "remember that I prefer terse answers")
    did_work = worker.run_once(conn, engine)
    check("worker claimed and ran a turn", did_work)
    row = conn.execute("SELECT * FROM inbox ORDER BY id DESC LIMIT 1").fetchone()
    check("inbox row marked done", row["status"] == "done", f"status={row['status']}")
    check("reply landed in outbox", len(outbox_texts(conn)) >= 1)

    # --------------------------------------------------------------- 2. memory
    print("\n2. memory written through the MCP server")
    mem = config.MEMORY_DIR / "preferences.md"
    check("memory/preferences.md exists", mem.exists(), str(mem))
    if mem.exists():
        check("memory holds the fact",
              "terse" in mem.read_text().lower(), mem.read_text()[:120])

    db.push_inbox(conn, "console", "recall terse")
    worker.run_once(conn, engine)
    check("recall found it", any("terse" in t.lower() for t in outbox_texts(conn)))

    # ------------------------------------------------------------- 3. batching
    print("\n3. message batching")
    before = len(outbox_texts(conn))
    for part in ("first thought", "second thought", "third thought"):
        db.push_inbox(conn, "console", part)
    worker.run_once(conn, engine)
    pending = conn.execute(
        "SELECT COUNT(*) n FROM inbox WHERE status='pending'").fetchone()["n"]
    check("three messages consumed by one turn", pending == 0, f"pending={pending}")
    check("one reply, not three", len(outbox_texts(conn)) - before == 1)

    # --------------------------------------------- 4. the agent sets its own timer
    print("\n4. agent schedules its own wake-up")
    db.push_inbox(conn, "console", "remind me in 0.02 minutes to summarize my notes")
    worker.run_once(conn, engine)
    timers = db.armed_timers(conn)
    check("a timer was armed by the agent", len(timers) == 1,
          f"armed={len(timers)}")

    # ------------------------------------------------------------ 5. scheduler
    print("\n5. scheduler fires it into the inbox")
    time.sleep(1.5)                                   # let fire_at pass
    fired = scheduler.tick(conn)
    check("scheduler fired one timer", fired == 1, f"fired={fired}")
    wake = conn.execute(
        "SELECT * FROM inbox WHERE kind='timer' ORDER BY id DESC LIMIT 1").fetchone()
    check("wake-up is a normal inbox row", wake is not None and wake["status"] == "pending")

    before = len(outbox_texts(conn))
    worker.run_once(conn, engine)
    check("agent handled its own wake-up", len(outbox_texts(conn)) > before)
    check("timer did not re-arm itself", len(db.armed_timers(conn)) == 0)

    # --------------------------------------------------------------- 6. cron
    print("\n6. cron timers")
    db.add_timer(conn, "nightly dream", cron="0 3 * * *")
    at_3am = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
    check("cron fires at 03:00", scheduler.tick(conn, now=at_3am) == 1)
    check("cron does not double-fire in the same minute",
          scheduler.tick(conn, now=at_3am) == 0)
    check("cron timer stays armed",
          any(t["cron"] for t in db.armed_timers(conn)))
    conn.execute("DELETE FROM inbox WHERE status='pending'")   # drop the dream row

    # ----------------------------------------------------- 7. permission gate
    print("\n7. permission gate blocks until a human decides")
    db.push_inbox(conn, "console", "push the branch to origin")

    done = threading.Event()

    def run_turn():
        c2 = db.connect()
        try:
            worker.run_once(c2, engine)
        finally:
            c2.close()
            done.set()

    threading.Thread(target=run_turn, daemon=True).start()

    approval = None
    for _ in range(100):                               # up to 10s
        rows = db.pending_approvals(conn)
        if rows:
            approval = rows[0]
            break
        time.sleep(0.1)
    check("agent requested approval", approval is not None)
    check("turn is still blocked", not done.is_set(),
          "the engine returned before a decision was made")

    if approval is not None:
        req = conn.execute(
            "SELECT * FROM outbox WHERE kind='approval_request' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        check("approval request reached the channel", req is not None)
        db.decide_approval(conn, approval["id"], "approved", decided_by="smoke-test")

    done.wait(timeout=20)
    check("turn resumed after approval", done.is_set())
    check("agent reported it acted",
          any("Approved" in t or "Pushed" in t for t in outbox_texts(conn)))

    # ------------------------------------------------------------ 8. denial
    print("\n8. a denial actually stops it")
    db.push_inbox(conn, "console", "deploy to production")
    done2 = threading.Event()

    def run_turn2():
        c3 = db.connect()
        try:
            worker.run_once(c3, engine)
        finally:
            c3.close()
            done2.set()

    threading.Thread(target=run_turn2, daemon=True).start()
    approval2 = None
    for _ in range(100):
        rows = db.pending_approvals(conn)
        if rows:
            approval2 = rows[0]
            break
        time.sleep(0.1)
    check("second approval requested", approval2 is not None)
    if approval2:
        db.decide_approval(conn, approval2["id"], "denied", decided_by="smoke-test")
    done2.wait(timeout=20)
    texts = outbox_texts(conn)
    check("turn finished", done2.is_set())
    check("denial was respected (no 'Pushed' after denial)",
          any("Denied" in t for t in texts[-3:]),
          f"tail={texts[-2:]}")

    # ------------------------------------------------------------ 9. durability
    print("\n9. state survives a restart")
    conn.close()
    conn = db.connect()
    turns = conn.execute("SELECT COUNT(*) n FROM conversations").fetchone()["n"]
    check("conversation log persisted", turns > 0, f"turns={turns}")
    check("approvals persisted",
          conn.execute("SELECT COUNT(*) n FROM approvals").fetchone()["n"] == 2)

    conn.close()
    print()
    if _failures:
        print(f"\033[31m{_failures} check(s) failed\033[0m\n")
        return 1
    print("\033[32mall checks passed\033[0m\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
