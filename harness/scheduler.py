"""The scheduler: the only thing in the harness that creates work unprompted.

It does not run the agent. It writes inbox rows, exactly like a human message
would. That symmetry is the whole trick -- the worker cannot tell the
difference between 'you texted me' and 'I woke myself up', so there is no
second code path to maintain.
"""
import signal
import sys
import time
from datetime import datetime, timezone

from . import config, cronlite, db

_running = True


def _stop(signum, frame):
    global _running
    _running = False
    print("[scheduler] shutting down", flush=True)


def due_oneshot(row, now: datetime) -> bool:
    if not row["fire_at"]:
        return False
    try:
        fire_at = datetime.fromisoformat(row["fire_at"])
    except ValueError:
        return False
    if fire_at.tzinfo is None:
        fire_at = fire_at.replace(tzinfo=timezone.utc)
    return fire_at <= now


def due_cron(row, now: datetime) -> bool:
    if not row["cron"] or not cronlite.is_valid(row["cron"]):
        return False
    if not cronlite.matches(row["cron"], now):
        return False
    # One fire per minute, even if we poll several times inside it.
    last = row["last_fired_at"]
    return not (last and last[:16] == now.isoformat()[:16])


def tick(conn, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    fired = 0
    for row in db.armed_timers(conn):
        oneshot = due_oneshot(row, now)
        recurring = due_cron(row, now)
        if not (oneshot or recurring):
            continue
        db.push_inbox(conn, row["source"], row["note"], kind="timer",
                      external_id=row["external_id"])
        # Stamp the *logical* fire minute, not the wall clock: the cron dedupe
        # compares against `now`, and in tests `now` is injected.
        stamp = now.replace(microsecond=0).isoformat()
        if oneshot:
            conn.execute(
                "UPDATE timers SET status='fired', last_fired_at=? WHERE id=?",
                (stamp, row["id"]),
            )
        else:
            conn.execute(
                "UPDATE timers SET last_fired_at=? WHERE id=?",
                (stamp, row["id"]),
            )
        fired += 1
        print(f"[scheduler] fired timer #{row['id']}: {row['note'][:70]}", flush=True)
    return fired


def main() -> None:
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    db.init()
    conn = db.connect()
    print(f"[scheduler] up; polling every {config.SCHEDULER_POLL_SEC}s", flush=True)
    try:
        while _running:
            try:
                tick(conn)
            except Exception as exc:
                print(f"[scheduler] loop error: {exc!r}", file=sys.stderr, flush=True)
            time.sleep(config.SCHEDULER_POLL_SEC)
    finally:
        conn.close()
        print("[scheduler] stopped", flush=True)


if __name__ == "__main__":
    main()
