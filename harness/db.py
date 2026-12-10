"""The spine of the harness.

Every subsystem (worker, scheduler, channels, MCP server) meets here and
nowhere else. No process calls another process directly. That is what makes
the harness crash-safe: kill anything, restart it, and the queues are intact.
"""
import json
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS inbox (
  id          INTEGER PRIMARY KEY,
  source      TEXT NOT NULL,                      -- console | telegram | timer | webhook
  external_id TEXT,                               -- e.g. telegram chat id
  kind        TEXT NOT NULL DEFAULT 'message',    -- message | timer | system
  text        TEXT NOT NULL,
  status      TEXT NOT NULL DEFAULT 'pending',    -- pending | claimed | done | error
  error       TEXT,
  created_at  TEXT NOT NULL,
  claimed_at  TEXT,
  done_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_inbox_status ON inbox(status, id);

CREATE TABLE IF NOT EXISTS outbox (
  id          INTEGER PRIMARY KEY,
  task_id     INTEGER,
  target      TEXT NOT NULL,                      -- console | telegram
  external_id TEXT,
  kind        TEXT NOT NULL DEFAULT 'message',    -- message | approval_request | approval_result
  text        TEXT NOT NULL,
  payload     TEXT,                               -- JSON blob (e.g. approval id)
  status      TEXT NOT NULL DEFAULT 'pending',    -- pending | sent
  created_at  TEXT NOT NULL,
  sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, id);

CREATE TABLE IF NOT EXISTS timers (
  id            INTEGER PRIMARY KEY,
  fire_at       TEXT,                             -- ISO-8601 UTC, one-shot
  cron          TEXT,                             -- 5-field cron, recurring
  note          TEXT NOT NULL,                    -- prompt delivered on wake
  source        TEXT NOT NULL DEFAULT 'console',  -- where the reply should go
  external_id   TEXT,
  status        TEXT NOT NULL DEFAULT 'armed',    -- armed | fired | cancelled
  created_at    TEXT NOT NULL,
  last_fired_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_timers_status ON timers(status);

CREATE TABLE IF NOT EXISTS approvals (
  id          INTEGER PRIMARY KEY,
  task_id     INTEGER,
  tool_name   TEXT NOT NULL,
  tool_input  TEXT,
  reason      TEXT,
  status      TEXT NOT NULL DEFAULT 'pending',    -- pending | approved | denied | expired
  decided_by  TEXT,
  created_at  TEXT NOT NULL,
  decided_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status);

CREATE TABLE IF NOT EXISTS conversations (
  id         INTEGER PRIMARY KEY,
  task_id    INTEGER,
  role       TEXT NOT NULL,                       -- user | agent | system
  text       TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_created ON conversations(created_at);

-- Lets a conversation keep its Claude Code session across separate turns.
CREATE TABLE IF NOT EXISTS sessions (
  key        TEXT PRIMARY KEY,                    -- "<source>:<external_id>"
  session_id TEXT,
  updated_at TEXT
);
"""


def now() -> str:
    """UTC, ISO-8601, second precision. Stored as TEXT so it sorts lexically."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path or config.DB_PATH)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    # WAL lets the scheduler, worker and channels read while one writes.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init(path: Path | None = None) -> None:
    conn = connect(path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# inbox
# --------------------------------------------------------------------------- #

def push_inbox(conn, source: str, text: str, *, kind: str = "message",
               external_id: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO inbox(source, external_id, kind, text, created_at) "
        "VALUES(?,?,?,?,?)",
        (source, external_id, kind, text, now()),
    )
    return int(cur.lastrowid)


def claim_next(conn) -> sqlite3.Row | None:
    """Atomically take the oldest pending row.

    The UPDATE...WHERE status='pending' is the lock: if two workers race, only
    one sees rowcount == 1. No external lock service needed.
    """
    while True:
        row = conn.execute(
            "SELECT * FROM inbox WHERE status='pending' ORDER BY id LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        cur = conn.execute(
            "UPDATE inbox SET status='claimed', claimed_at=? "
            "WHERE id=? AND status='pending'",
            (now(), row["id"]),
        )
        if cur.rowcount == 1:
            return conn.execute(
                "SELECT * FROM inbox WHERE id=?", (row["id"],)
            ).fetchone()
        # Lost the race; try the next row.


def drain_same_source(conn, row: sqlite3.Row, limit: int = 10) -> list[sqlite3.Row]:
    """Message batching.

    If you fire off three messages in a row, we answer once with all three
    rather than starting three separate turns.
    """
    rows = conn.execute(
        "SELECT * FROM inbox WHERE status='pending' AND kind='message' "
        "AND source=? AND IFNULL(external_id,'')=IFNULL(?,'') "
        "ORDER BY id LIMIT ?",
        (row["source"], row["external_id"], limit),
    ).fetchall()
    claimed = []
    for r in rows:
        cur = conn.execute(
            "UPDATE inbox SET status='claimed', claimed_at=? "
            "WHERE id=? AND status='pending'",
            (now(), r["id"]),
        )
        if cur.rowcount == 1:
            claimed.append(r)
    return claimed


def finish_inbox(conn, task_id: int, status: str, error: str | None = None) -> None:
    conn.execute(
        "UPDATE inbox SET status=?, error=?, done_at=? WHERE id=?",
        (status, error, now(), task_id),
    )


# --------------------------------------------------------------------------- #
# outbox
# --------------------------------------------------------------------------- #

def push_outbox(conn, target: str, text: str, *, task_id: int | None = None,
                kind: str = "message", external_id: str | None = None,
                payload: dict[str, Any] | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO outbox(task_id, target, external_id, kind, text, payload, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (task_id, target, external_id, kind, text,
         json.dumps(payload) if payload else None, now()),
    )
    return int(cur.lastrowid)


def pending_outbox(conn, target: str, limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM outbox WHERE status='pending' AND target=? ORDER BY id LIMIT ?",
        (target, limit),
    ).fetchall()


def mark_sent(conn, out_id: int) -> None:
    conn.execute(
        "UPDATE outbox SET status='sent', sent_at=? WHERE id=?", (now(), out_id)
    )


# --------------------------------------------------------------------------- #
# timers
# --------------------------------------------------------------------------- #

def add_timer(conn, note: str, *, fire_at: str | None = None,
              cron: str | None = None, source: str = "console",
              external_id: str | None = None) -> int:
    if not fire_at and not cron:
        raise ValueError("a timer needs either fire_at or cron")
    cur = conn.execute(
        "INSERT INTO timers(fire_at, cron, note, source, external_id, created_at) "
        "VALUES(?,?,?,?,?,?)",
        (fire_at, cron, note, source, external_id, now()),
    )
    return int(cur.lastrowid)


def armed_timers(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM timers WHERE status='armed' ORDER BY id"
    ).fetchall()


def cancel_timer(conn, timer_id: int) -> bool:
    cur = conn.execute(
        "UPDATE timers SET status='cancelled' WHERE id=? AND status='armed'",
        (timer_id,),
    )
    return cur.rowcount == 1


# --------------------------------------------------------------------------- #
# approvals
# --------------------------------------------------------------------------- #

def create_approval(conn, task_id: int | None, tool_name: str,
                    tool_input: Any, reason: str | None) -> int:
    cur = conn.execute(
        "INSERT INTO approvals(task_id, tool_name, tool_input, reason, created_at) "
        "VALUES(?,?,?,?,?)",
        (task_id, tool_name,
         json.dumps(tool_input, default=str) if tool_input is not None else None,
         reason, now()),
    )
    return int(cur.lastrowid)


def decide_approval(conn, approval_id: int, status: str,
                    decided_by: str = "human") -> bool:
    cur = conn.execute(
        "UPDATE approvals SET status=?, decided_by=?, decided_at=? "
        "WHERE id=? AND status='pending'",
        (status, decided_by, now(), approval_id),
    )
    return cur.rowcount == 1


def get_approval(conn, approval_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM approvals WHERE id=?", (approval_id,)
    ).fetchone()


def pending_approvals(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM approvals WHERE status='pending' ORDER BY id"
    ).fetchall()


# --------------------------------------------------------------------------- #
# conversations + sessions
# --------------------------------------------------------------------------- #

def log_turn(conn, task_id: int | None, role: str, text: str) -> None:
    conn.execute(
        "INSERT INTO conversations(task_id, role, text, created_at) VALUES(?,?,?,?)",
        (task_id, role, text, now()),
    )


def search_conversations(conn, query: str, limit: int = 10) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM conversations WHERE text LIKE ? "
        "ORDER BY id DESC LIMIT ?",
        (f"%{query}%", limit),
    ).fetchall()


def get_session(conn, key: str) -> str | None:
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE key=?", (key,)
    ).fetchone()
    return row["session_id"] if row else None


def set_session(conn, key: str, session_id: str) -> None:
    conn.execute(
        "INSERT INTO sessions(key, session_id, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET session_id=excluded.session_id, "
        "updated_at=excluded.updated_at",
        (key, session_id, now()),
    )
