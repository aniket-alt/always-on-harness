"""The harness's MCP server: the agent's hands.

This is the keystone of the design. The agent is a *subprocess* -- it cannot
call our Python functions. So the harness exposes itself as an MCP server over
stdio, and Claude Code is launched with --mcp-config pointing at it. The agent
then has real tools that write back into the harness while a turn is running:

    say            -> push a message to the outbox mid-task
    set_timer      -> schedule its own future wake-up
    cancel_timer   -> and undo one
    list_timers    -> see what it has pending
    remember       -> append to its durable memory file
    recall         -> search its own conversation history
    request_approval -> explicitly ask the human before doing something
    approve_tool   -> the permission gate Claude Code calls automatically

`approve_tool` is wired to Claude Code's --permission-prompt-tool, which means
*any* tool use outside the allowlist is routed here and physically blocks the
agent until a human answers. The pause is real, not simulated.

Protocol is JSON-RPC 2.0 over stdio, hand-rolled -- no MCP SDK dependency.
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness import config, cronlite, db  # noqa: E402

SERVER_NAME = "harness"

# Context about the turn we are serving, handed down by the worker via env.
TASK_ID = int(os.environ.get("HARNESS_TASK_ID", "0")) or None
TARGET = os.environ.get("HARNESS_TARGET", config.DEFAULT_TARGET)
EXTERNAL_ID = os.environ.get("HARNESS_EXTERNAL_ID") or None


def log(msg: str) -> None:
    """stderr only -- stdout is the protocol channel and must stay clean."""
    print(f"[mcp] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# tool implementations
# --------------------------------------------------------------------------- #

def t_say(args: dict) -> str:
    text = (args.get("text") or "").strip()
    if not text:
        return "Nothing to say: 'text' was empty."
    conn = db.connect()
    try:
        db.push_outbox(conn, TARGET, text, task_id=TASK_ID, external_id=EXTERNAL_ID)
        db.log_turn(conn, TASK_ID, "agent", text)
    finally:
        conn.close()
    return "Delivered to the user."


def t_set_timer(args: dict) -> str:
    note = (args.get("note") or "").strip()
    if not note:
        return "Refused: a timer needs a 'note' -- the prompt your future self receives."

    in_minutes = args.get("in_minutes")
    at = args.get("at")
    cron = args.get("cron")

    fire_at = None
    if cron:
        if not cronlite.is_valid(cron):
            return f"Refused: {cron!r} is not a valid 5-field cron expression."
    elif in_minutes is not None:
        try:
            mins = float(in_minutes)
        except (TypeError, ValueError):
            return "Refused: 'in_minutes' must be a number."
        if mins <= 0:
            return "Refused: 'in_minutes' must be positive."
        fire_at = (datetime.now(timezone.utc) + timedelta(minutes=mins)) \
            .replace(microsecond=0).isoformat()
    elif at:
        try:
            parsed = datetime.fromisoformat(str(at))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            fire_at = parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()
        except ValueError:
            return "Refused: 'at' must be ISO-8601, e.g. 2026-12-10T14:30:00Z."
    else:
        return "Refused: give one of 'in_minutes', 'at', or 'cron'."

    conn = db.connect()
    try:
        tid = db.add_timer(conn, note, fire_at=fire_at, cron=cron,
                           source=TARGET, external_id=EXTERNAL_ID)
    finally:
        conn.close()
    when = f"cron {cron}" if cron else f"at {fire_at}"
    return f"Timer #{tid} armed ({when}). You will be woken with: {note}"


def t_cancel_timer(args: dict) -> str:
    try:
        tid = int(args.get("timer_id"))
    except (TypeError, ValueError):
        return "Refused: 'timer_id' must be an integer."
    conn = db.connect()
    try:
        ok = db.cancel_timer(conn, tid)
    finally:
        conn.close()
    return f"Timer #{tid} cancelled." if ok else f"No armed timer #{tid}."


def t_list_timers(args: dict) -> str:
    conn = db.connect()
    try:
        rows = db.armed_timers(conn)
    finally:
        conn.close()
    if not rows:
        return "No armed timers."
    return "\n".join(
        f"#{r['id']} {'cron ' + r['cron'] if r['cron'] else 'at ' + (r['fire_at'] or '?')}"
        f" -- {r['note']}"
        for r in rows
    )


def t_remember(args: dict) -> str:
    text = (args.get("text") or "").strip()
    if not text:
        return "Refused: 'text' was empty."
    topic = (args.get("topic") or "general").strip().replace("/", "-")
    config.MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    path = config.MEMORY_DIR / f"{topic}.md"
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with path.open("a", encoding="utf-8") as fh:
        if path.stat().st_size == 0:
            fh.write(f"# {topic}\n\n")
        fh.write(f"- ({stamp}) {text}\n")
    return f"Written to memory/{path.name}."


def t_recall(args: dict) -> str:
    query = (args.get("query") or "").strip()
    if not query:
        return "Refused: 'query' was empty."
    out: list[str] = []

    conn = db.connect()
    try:
        rows = db.search_conversations(conn, query, limit=int(args.get("limit", 8)))
    finally:
        conn.close()
    if rows:
        out.append("From past conversations:")
        for r in rows:
            snippet = r["text"].replace("\n", " ")
            if len(snippet) > 220:
                snippet = snippet[:220] + "..."
            out.append(f"  [{r['created_at']}] {r['role']}: {snippet}")

    hits: list[str] = []
    if config.MEMORY_DIR.exists():
        for p in sorted(config.MEMORY_DIR.glob("*.md")):
            for line in p.read_text(encoding="utf-8").splitlines():
                if query.lower() in line.lower():
                    hits.append(f"  {p.name}: {line.strip()}")
    if hits:
        out.append("From memory files:")
        out.extend(hits[:20])

    return "\n".join(out) if out else f"Nothing found for {query!r}."


# --------------------------------------------------------------------------- #
# the approval gate
# --------------------------------------------------------------------------- #

def _await_decision(approval_id: int) -> str:
    """Block until a human decides, or the timeout expires.

    This is a deliberately plain polling loop. The agent process is genuinely
    suspended here -- it is waiting on a DB row that only a human can change.
    """
    deadline = time.monotonic() + config.APPROVAL_TIMEOUT_SEC
    while time.monotonic() < deadline:
        conn = db.connect()
        try:
            row = db.get_approval(conn, approval_id)
        finally:
            conn.close()
        if row is None:
            return "denied"
        if row["status"] != "pending":
            return row["status"]
        time.sleep(1.0)

    conn = db.connect()
    try:
        db.decide_approval(conn, approval_id, "expired", decided_by="timeout")
    finally:
        conn.close()
    return "expired"


def _request(tool_name: str, tool_input, reason: str | None) -> tuple[str, int]:
    conn = db.connect()
    try:
        approval_id = db.create_approval(conn, TASK_ID, tool_name, tool_input, reason)
        pretty = json.dumps(tool_input, indent=2, default=str)[:800] \
            if tool_input is not None else "(no arguments)"
        db.push_outbox(
            conn, TARGET,
            f"Approval needed\n\nAction: {tool_name}\n"
            f"{'Why: ' + reason if reason else ''}\n\n{pretty}",
            task_id=TASK_ID, kind="approval_request", external_id=EXTERNAL_ID,
            payload={"approval_id": approval_id},
        )
    finally:
        conn.close()
    log(f"approval #{approval_id} requested for {tool_name}; blocking")
    return _await_decision(approval_id), approval_id


def t_request_approval(args: dict) -> str:
    action = (args.get("action") or "").strip()
    if not action:
        return "Refused: 'action' was empty."
    status, aid = _request(action, args.get("details"), args.get("reason"))
    return {
        "approved": f"Approved (#{aid}). Go ahead.",
        "denied": f"Denied (#{aid}). Do not do it; tell the user why it mattered.",
        "expired": f"No answer within the window (#{aid}). Treat as denied.",
    }.get(status, f"Unresolved (#{aid}).")


def t_approve_tool(args: dict) -> dict:
    """Claude Code's --permission-prompt-tool target.

    Must return Claude Code's permission verdict shape, not prose.
    """
    tool_name = args.get("tool_name") or args.get("toolName") or "unknown"
    tool_input = args.get("input", args.get("tool_input"))

    if tool_name in config.AUTO_ALLOWED_TOOLS:
        return {"behavior": "allow", "updatedInput": tool_input or {}}

    status, aid = _request(tool_name, tool_input, "Claude Code permission gate")
    if status == "approved":
        return {"behavior": "allow", "updatedInput": tool_input or {}}
    msg = {
        "denied": f"The user denied this action (approval #{aid}).",
        "expired": f"No decision within the approval window (#{aid}); treated as denied.",
    }.get(status, f"Approval #{aid} unresolved; treated as denied.")
    return {"behavior": "deny", "message": msg}


# --------------------------------------------------------------------------- #
# tool registry
# --------------------------------------------------------------------------- #

TOOLS = [
    {
        "name": "say",
        "description": "Send a message to the user immediately, without ending "
                       "your turn. Use this to report progress during long work.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "description": "What to tell the user."}},
            "required": ["text"],
        },
        "handler": t_say,
    },
    {
        "name": "set_timer",
        "description": "Schedule your own future wake-up. Give exactly one of "
                       "in_minutes, at, or cron. The 'note' is the prompt your "
                       "future self will receive, so write it for a reader with "
                       "no memory of now.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "Prompt delivered on wake."},
                "in_minutes": {"type": "number", "description": "Fire this many minutes from now."},
                "at": {"type": "string", "description": "ISO-8601 instant, e.g. 2026-12-10T14:30:00Z."},
                "cron": {"type": "string", "description": "5-field cron for a recurring wake."},
            },
            "required": ["note"],
        },
        "handler": t_set_timer,
    },
    {
        "name": "cancel_timer",
        "description": "Cancel an armed timer by id.",
        "inputSchema": {
            "type": "object",
            "properties": {"timer_id": {"type": "integer"}},
            "required": ["timer_id"],
        },
        "handler": t_cancel_timer,
    },
    {
        "name": "list_timers",
        "description": "List your armed timers.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": t_list_timers,
    },
    {
        "name": "remember",
        "description": "Append a durable fact to your memory files. Use for things "
                       "that should survive this conversation. Group with 'topic'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "topic": {"type": "string", "description": "Memory file to append to, e.g. 'preferences'."},
            },
            "required": ["text"],
        },
        "handler": t_remember,
    },
    {
        "name": "recall",
        "description": "Search your past conversations and memory files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
            "required": ["query"],
        },
        "handler": t_recall,
    },
    {
        "name": "request_approval",
        "description": "Ask the human to approve something before you do it. Blocks "
                       "until they answer. Use for anything irreversible or outbound.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "Short name of the action."},
                "details": {"type": "object", "description": "Anything the human needs to judge it."},
                "reason": {"type": "string", "description": "Why you want to do this."},
            },
            "required": ["action"],
        },
        "handler": t_request_approval,
    },
    {
        "name": "approve_tool",
        "description": "Internal permission gate. Claude Code calls this; you do not.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string"},
                "input": {"type": "object"},
            },
            "required": ["tool_name"],
        },
        "handler": t_approve_tool,
        "raw": True,   # return value is a verdict dict, serialized as-is
    },
]

BY_NAME = {t["name"]: t for t in TOOLS}


def public_tools() -> list[dict]:
    return [
        {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
        for t in TOOLS
    ]


# --------------------------------------------------------------------------- #
# JSON-RPC plumbing
# --------------------------------------------------------------------------- #

def handle(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    # Notifications carry no id and get no reply.
    if req_id is None and method and method.startswith("notifications/"):
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code, message):
        return {"jsonrpc": "2.0", "id": req_id,
                "error": {"code": code, "message": message}}

    if method == "initialize":
        # Echo the client's protocol version back; we are version-agnostic.
        version = params.get("protocolVersion", "2024-11-05")
        return ok({
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "1.0.0"},
        })

    if method == "ping":
        return ok({})

    if method == "tools/list":
        return ok({"tools": public_tools()})

    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        tool = BY_NAME.get(name)
        if tool is None:
            return err(-32602, f"unknown tool: {name}")
        try:
            result = tool["handler"](args)
        except Exception as exc:                     # never kill the server
            log(f"tool {name} raised: {exc!r}")
            return ok({"content": [{"type": "text", "text": f"Tool error: {exc}"}],
                       "isError": True})
        text = json.dumps(result) if tool.get("raw") else str(result)
        return ok({"content": [{"type": "text", "text": text}], "isError": False})

    if method in ("resources/list", "prompts/list"):
        return ok({"resources": []} if method == "resources/list" else {"prompts": []})

    return err(-32601, f"method not found: {method}")


def serve(stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    db.init()                      # idempotent; the server may start first
    log(f"serving (task={TASK_ID} target={TARGET})")
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            log(f"bad json: {line[:120]}")
            continue
        try:
            resp = handle(req)
        except Exception as exc:
            log(f"handler crashed: {exc!r}")
            resp = {"jsonrpc": "2.0", "id": req.get("id"),
                    "error": {"code": -32603, "message": str(exc)}}
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
    log("stdin closed; exiting")


if __name__ == "__main__":
    serve()
