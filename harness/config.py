"""Central configuration. Everything is overridable by environment variable
so the same code runs on a laptop, in Docker, or in CI."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# --- storage -----------------------------------------------------------------
DB_PATH = Path(os.environ.get("HARNESS_DB", ROOT / "var" / "harness.db"))

# --- the agent's own workspace ----------------------------------------------
# The engine runs with cwd set here, so the agent's file tools are scoped to
# its workspace and cannot reach the harness source.
AGENT_DIR = Path(os.environ.get("HARNESS_AGENT_DIR", ROOT / "agent"))
MEMORY_DIR = AGENT_DIR / "memory"

# --- engine ------------------------------------------------------------------
# "claude" -> real Claude Code CLI;  "mock" -> in-repo test double.
ENGINE = os.environ.get("HARNESS_ENGINE", "claude")
CLAUDE_BIN = os.environ.get("HARNESS_CLAUDE_BIN", "claude")
MODEL = os.environ.get("HARNESS_MODEL", "")          # "" = CLI default
ENGINE_TIMEOUT = int(os.environ.get("HARNESS_ENGINE_TIMEOUT", "600"))

# --- loop timings ------------------------------------------------------------
WORKER_POLL_SEC = float(os.environ.get("HARNESS_WORKER_POLL", "1.0"))
SCHEDULER_POLL_SEC = float(os.environ.get("HARNESS_SCHEDULER_POLL", "20.0"))
# How long to wait for more messages before starting a turn (message batching).
BATCH_WINDOW_SEC = float(os.environ.get("HARNESS_BATCH_WINDOW", "1.5"))

# --- permissions -------------------------------------------------------------
# Tools the agent may use without asking. Anything else hits the approval gate.
AUTO_ALLOWED_TOOLS = [
    t for t in os.environ.get(
        "HARNESS_AUTO_ALLOWED",
        "Read,Glob,Grep,LS,TodoWrite,WebFetch,WebSearch,"
        "mcp__harness__say,mcp__harness__set_timer,mcp__harness__cancel_timer,"
        "mcp__harness__list_timers,mcp__harness__remember,mcp__harness__recall",
    ).split(",") if t.strip()
]
# Seconds to wait for a human decision before auto-denying.
APPROVAL_TIMEOUT_SEC = int(os.environ.get("HARNESS_APPROVAL_TIMEOUT", "900"))

# How Claude Code is told to consult the gate:
#   "prompt-tool" -> --permission-prompt-tool mcp__harness__approve_tool
#   "hook"        -> a PreToolUse hook in the agent workspace's settings.json
# Both end up in the same approval row and the same blocking wait; only the
# route differs. Use "hook" if your CLI build does not accept the flag.
GATE_MODE = os.environ.get("HARNESS_GATE", "prompt-tool")

# --- channels ----------------------------------------------------------------
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

DEFAULT_TARGET = os.environ.get("HARNESS_DEFAULT_TARGET", "console")
