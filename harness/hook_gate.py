"""Permission gate as a Claude Code PreToolUse hook.

A second, independent route to the same approval gate. Claude Code's
`--permission-prompt-tool` is the primary path (see harness/mcp_server.py), but
it is not listed in every CLI build's `--help`, so this exists as a fallback
that relies only on the documented hooks mechanism.

Contract: Claude Code pipes a JSON object on stdin describing the pending tool
use, and reads a decision from stdout:

    {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                            "permissionDecision": "allow" | "deny",
                            "permissionDecisionReason": "..."}}

The decision logic is shared with the MCP path -- both call the same approval
row and the same blocking wait -- so the human experience is identical whether
the gate is reached by hook or by prompt tool.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from harness import config, db  # noqa: E402
from harness import mcp_server as gate  # noqa: E402


def decide(payload: dict) -> dict:
    # A hook can fire before the worker has touched the database.
    db.init()
    tool_name = (payload.get("tool_name") or payload.get("toolName")
                 or payload.get("tool") or "unknown")
    tool_input = payload.get("tool_input", payload.get("input"))

    if tool_name in config.AUTO_ALLOWED_TOOLS:
        return {"permissionDecision": "allow",
                "permissionDecisionReason": "pre-approved by HARNESS_AUTO_ALLOWED"}

    status, aid = gate._request(tool_name, tool_input, "Claude Code PreToolUse hook")
    if status == "approved":
        return {"permissionDecision": "allow",
                "permissionDecisionReason": f"approved by a human (#{aid})"}
    reason = {
        "denied": f"The user denied this action (approval #{aid}).",
        "expired": f"No decision within the approval window (#{aid}); treated as denied.",
    }.get(status, f"Approval #{aid} unresolved; treated as denied.")
    return {"permissionDecision": "deny", "permissionDecisionReason": reason}


def main() -> int:
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}

    try:
        decision = decide(payload)
    except Exception as exc:
        # Fail closed: an error in the gate must never become an allow.
        decision = {"permissionDecision": "deny",
                    "permissionDecisionReason": f"approval gate error: {exc}"}

    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
