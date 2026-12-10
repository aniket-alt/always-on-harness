"""The worker: drains the inbox, one turn at a time.

It is deliberately boring and single-threaded. Serial execution means the
agent never races itself over its own memory files, and 'what is the agent
doing right now' has exactly one answer.
"""
import signal
import sys
import time

from . import config, db
from .engine import get_engine

_running = True


def _stop(signum, frame):
    global _running
    _running = False
    print("[worker] shutting down after this turn", flush=True)


def build_prompt(rows) -> str:
    """Turn claimed inbox rows into one prompt.

    A timer wake is framed explicitly, because the agent has no memory of
    setting it -- the note is the only context it gets.
    """
    first = rows[0]
    if first["kind"] == "timer":
        return (
            "[Scheduled wake-up]\n"
            "You set a timer earlier. This is the note you left for yourself:\n\n"
            f"{first['text']}\n\n"
            "Act on it now. Use the 'say' tool to report back to the user -- they "
            "are not necessarily watching, so be self-contained. If there is "
            "nothing to do, say so briefly."
        )
    if first["kind"] == "system":
        return first["text"]

    texts = [r["text"] for r in rows]
    if len(texts) == 1:
        return texts[0]
    joined = "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))
    return ("The user sent several messages while you were busy. "
            f"Answer them together:\n\n{joined}")


def handle(conn, rows, engine) -> None:
    task_id = rows[0]["id"]
    source = rows[0]["source"]
    external_id = rows[0]["external_id"]
    kind = rows[0]["kind"]
    # Timer rows carry the delivery target the timer was created with.
    target = source if source in ("console", "telegram") else config.DEFAULT_TARGET

    prompt = build_prompt(rows)
    for r in rows:
        db.log_turn(conn, task_id, "user" if r["kind"] == "message" else "system",
                    r["text"])

    session_key = f"{source}:{external_id or ''}"
    session_id = db.get_session(conn, session_key)

    print(f"[worker] task #{task_id} ({kind}/{source}) -> engine", flush=True)
    started = time.monotonic()
    result = engine.run(prompt, task_id=task_id, target=target,
                        external_id=external_id, session_id=session_id)
    elapsed = time.monotonic() - started

    if result.session_id:
        db.set_session(conn, session_key, result.session_id)

    if result.ok:
        # The agent may already have replied mid-turn via say(); only post the
        # final text if there is some, to avoid double-posting.
        if result.text:
            db.push_outbox(conn, target, result.text, task_id=task_id,
                           external_id=external_id)
            db.log_turn(conn, task_id, "agent", result.text)
        for r in rows:
            db.finish_inbox(conn, r["id"], "done")
        tools = f" tools={','.join(result.tool_calls)}" if result.tool_calls else ""
        print(f"[worker] task #{task_id} done in {elapsed:.1f}s{tools}", flush=True)
    else:
        msg = f"The agent failed on that one: {result.detail or 'unknown error'}"
        db.push_outbox(conn, target, msg, task_id=task_id, external_id=external_id)
        for r in rows:
            db.finish_inbox(conn, r["id"], "error", error=result.detail)
        print(f"[worker] task #{task_id} ERROR: {result.detail}", file=sys.stderr,
              flush=True)


def run_once(conn, engine) -> bool:
    """Process at most one turn. Returns True if there was work."""
    row = db.claim_next(conn)
    if row is None:
        return False
    rows = [row]
    if row["kind"] == "message":
        # Give fast-following messages a moment to land, then batch them.
        time.sleep(config.BATCH_WINDOW_SEC)
        rows += db.drain_same_source(conn, row)
    handle(conn, rows, engine)
    return True


def main() -> None:
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    db.init()
    engine = get_engine()
    conn = db.connect()
    print(f"[worker] up; engine={engine.name} db={config.DB_PATH}", flush=True)
    try:
        while _running:
            try:
                if not run_once(conn, engine):
                    time.sleep(config.WORKER_POLL_SEC)
            except Exception as exc:          # a bad turn must not kill the loop
                print(f"[worker] loop error: {exc!r}", file=sys.stderr, flush=True)
                time.sleep(2.0)
    finally:
        conn.close()
        print("[worker] stopped", flush=True)


if __name__ == "__main__":
    main()
