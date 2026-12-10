"""The engine: the only part of the harness that knows about a model.

Everything else -- inbox, scheduler, approvals, outbox -- is engine-agnostic.
Swapping the brain is a one-line config change, which is the point: the
harness is the product, the model is a dependency.

Two implementations:

  ClaudeCodeEngine  spawns `claude -p` headless, wires our MCP server in via
                    --mcp-config, and routes every non-allowlisted tool use
                    through --permission-prompt-tool so it hits our gate.

  MockEngine        a deterministic rule-based brain that speaks real MCP to
                    the real server. Lets the whole loop be demoed and tested
                    with no API key. Clearly a test double, not a model.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import config
from .mcpclient import MCPClient

HARNESS_ROOT = Path(__file__).resolve().parent.parent


@dataclass
class EngineResult:
    text: str                       # final reply, or "" if the agent only used say()
    session_id: str | None = None   # lets the next turn resume the conversation
    ok: bool = True
    detail: str = ""
    tool_calls: list[str] = field(default_factory=list)


def _child_env(task_id: int, target: str, external_id: str | None) -> dict:
    """Context the MCP server needs, passed down the process tree."""
    env = os.environ.copy()
    env["HARNESS_TASK_ID"] = str(task_id)
    env["HARNESS_TARGET"] = target
    env["HARNESS_EXTERNAL_ID"] = external_id or ""
    env["HARNESS_DB"] = str(config.DB_PATH)
    env["PYTHONPATH"] = str(HARNESS_ROOT)
    return env


# --------------------------------------------------------------------------- #
# real engine
# --------------------------------------------------------------------------- #

class ClaudeCodeEngine:
    name = "claude"

    def _mcp_config_path(self) -> Path:
        """Write the MCP stanza Claude Code needs to launch our server."""
        path = config.DB_PATH.parent / "mcp-config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "mcpServers": {
                "harness": {
                    "command": sys.executable,
                    "args": [str(HARNESS_ROOT / "harness" / "mcp_server.py")],
                    # env is inherited from the claude process, which the worker
                    # already seeded with the task context.
                }
            }
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    def _write_hook_settings(self) -> None:
        """Install the PreToolUse hook in the agent workspace.

        Used when GATE_MODE is "hook". The command is written with absolute
        paths because Claude Code runs hooks with an unspecified cwd.
        """
        settings_dir = config.AGENT_DIR / ".claude"
        settings_dir.mkdir(parents=True, exist_ok=True)
        path = settings_dir / "settings.json"

        hook_cmd = (f'"{sys.executable}" -I '
                    f'"{HARNESS_ROOT / "harness" / "hook_gate.py"}"')
        settings = {}
        if path.exists():
            try:
                settings = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                settings = {}
        settings.setdefault("hooks", {})["PreToolUse"] = [{
            "matcher": "*",
            "hooks": [{"type": "command", "command": hook_cmd}],
        }]
        path.write_text(json.dumps(settings, indent=2), encoding="utf-8")

    @staticmethod
    def _launcher() -> list[str] | None:
        """Resolve how to actually start the CLI on this platform.

        On Windows, npm installs `claude` as `claude.cmd`. Two things follow:
        plain `subprocess` cannot find it (CreateProcess does not apply
        PATHEXT, so the name resolves to nothing), and since Python 3.12 it
        refuses to execute `.cmd`/`.bat` directly at all. `shutil.which` does
        honour PATHEXT, and cmd.exe can run the shim.
        """
        exe = shutil.which(config.CLAUDE_BIN)
        if exe is None:
            return None
        if os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
            return ["cmd", "/c", exe]
        return [exe]

    def run(self, prompt: str, *, task_id: int, target: str,
            external_id: str | None = None,
            session_id: str | None = None) -> EngineResult:
        launcher = self._launcher()
        if launcher is None:
            return EngineResult(
                "", ok=False,
                detail=(f"could not find {config.CLAUDE_BIN!r} on PATH. "
                        "Install it with `npm install -g @anthropic-ai/claude-code`, "
                        "or set HARNESS_CLAUDE_BIN to its full path."))
        argv = [
            *launcher,
            # The prompt goes in on stdin, not argv: it is user text, and
            # routing it through cmd.exe would expose & | < > ^ to the shell.
            "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--mcp-config", str(self._mcp_config_path()),
            "--allowedTools", ",".join(config.AUTO_ALLOWED_TOOLS),
        ]
        if config.GATE_MODE == "hook":
            self._write_hook_settings()
            # Fail closed: anything the hook does not explicitly allow, and that
            # would otherwise prompt, is denied rather than left hanging.
            argv += ["--permission-prompts", "none"]
        else:
            # Any tool not in the allowlist is routed to our approval gate.
            argv += ["--permission-prompt-tool", "mcp__harness__approve_tool"]
        if config.MODEL:
            argv += ["--model", config.MODEL]
        if session_id:
            argv += ["--resume", session_id]

        config.AGENT_DIR.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(
                argv,
                input=prompt,                    # see the note on argv above
                cwd=str(config.AGENT_DIR),       # scope the agent's file tools
                env=_child_env(task_id, target, external_id),
                capture_output=True, text=True,
                timeout=config.ENGINE_TIMEOUT,
            )
        except FileNotFoundError:
            return EngineResult("", ok=False,
                                detail=f"could not launch {' '.join(argv[:3])}")
        except subprocess.TimeoutExpired:
            return EngineResult("", ok=False,
                                detail=f"engine timed out after {config.ENGINE_TIMEOUT}s")

        return self._parse_stream(proc.stdout, proc.stderr, proc.returncode)

    @staticmethod
    def _parse_stream(stdout: str, stderr: str, rc: int) -> EngineResult:
        """stream-json emits one JSON object per line; the last 'result' wins."""
        text, sid, ok, detail = "", None, True, ""
        tool_calls: list[str] = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if evt.get("session_id"):
                sid = evt["session_id"]
            # Collect tool names for the activity log.
            if evt.get("type") == "assistant":
                for block in (evt.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_calls.append(block.get("name", "?"))
            if evt.get("type") == "result":
                text = evt.get("result") or ""
                if evt.get("is_error"):
                    ok, detail = False, text or "engine reported is_error"
        if rc != 0 and not text:
            ok = False
            detail = detail or (stderr.strip()[-500:] or f"exit code {rc}")
        return EngineResult(text.strip(), session_id=sid, ok=ok,
                            detail=detail, tool_calls=tool_calls)


# --------------------------------------------------------------------------- #
# test double
# --------------------------------------------------------------------------- #

class MockEngine:
    """A scripted brain, so the harness is testable without a model.

    It is a real MCP *client*: it launches harness.mcp_server as a subprocess
    and calls tools over stdio exactly as Claude Code would. So a passing test
    proves the queue, the scheduler, the gate and the protocol all work -- only
    the reasoning is faked.

    Intent matching is line-oriented and word-bounded. That is not fussiness:
    a substring match turned "my deploys go out on Fridays" into a deployment
    approval request during testing, and a whole-prompt match built a timer
    note out of the message-batching header.
    """
    name = "mock"

    # \b matters: "deploys" must not match "deploy".
    RE_APPROVE = re.compile(
        r"\b(git\s+push|push|deploy|publish|delete|rm\s+-rf|send\s+the\s+email)\b",
        re.I)
    RE_DURATION = re.compile(r"\bin\s+(\d+(?:\.\d+)?)\s*(second|minute|hour)s?\b", re.I)
    RE_REMIND = re.compile(r"\b(remind|check\s+back|check\s+in|wake|later|follow\s+up)\b", re.I)
    RE_REMEMBER = re.compile(r"\bremember\s+(?:that\s+)?(.+)", re.I)
    RE_RECALL = re.compile(r"\b(?:recall|what\s+do\s+you\s+know\s+about)\s+(.+)", re.I)
    MINUTES = {"second": 1 / 60, "minute": 1.0, "hour": 60.0}

    @staticmethod
    def _lines(prompt: str) -> list[str]:
        """Split a prompt into candidate instruction lines.

        Drops the batching preamble and the numbering it adds, so a batched
        turn is matched as the separate messages it really is.
        """
        out = []
        for raw in prompt.splitlines():
            line = raw.strip()
            if not line or line.endswith(":"):
                continue
            if line.startswith("[") or line.startswith("The user sent"):
                continue
            out.append(re.sub(r"^\d+[.)]\s*", "", line))
        return out or [prompt.strip()]

    def _timer_note(self, line: str) -> str:
        """Strip the scheduling words, keep the actual instruction."""
        note = self.RE_DURATION.sub("", line)
        note = re.sub(r"\b(remind\s+me|check\s+back|check\s+in|wake\s+me|"
                      r"follow\s+up)\b", "", note, flags=re.I)
        note = re.sub(r"^\s*(and|then|to|,)\s+", "", note.strip(), flags=re.I)
        note = re.sub(r"\s{2,}", " ", note).strip(" ,.")
        return note or line

    def run(self, prompt: str, *, task_id: int, target: str,
            external_id: str | None = None,
            session_id: str | None = None) -> EngineResult:
        argv = [sys.executable, "-I",
                str(HARNESS_ROOT / "harness" / "mcp_server.py")]
        env = _child_env(task_id, target, external_id)
        calls: list[str] = []
        # A wake-up prompt mentions minutes in its own boilerplate; without this
        # guard the mock would re-arm a timer every time one fires.
        is_wake = prompt.startswith("[Scheduled wake-up]")

        try:
            with MCPClient(argv, env=env, cwd=HARNESS_ROOT) as mcp:
                replies: list[str] = []

                def call(tool: str, args: dict) -> str:
                    calls.append(tool)
                    return mcp.call(tool, args)

                for line in self._lines(prompt):
                    # 1. self-scheduling
                    dur = self.RE_DURATION.search(line)
                    if dur and not is_wake and self.RE_REMIND.search(line):
                        minutes = float(dur.group(1)) * self.MINUTES[dur.group(2).lower()]
                        replies.append(call("set_timer", {
                            "note": self._timer_note(line),
                            "in_minutes": minutes,
                        }))

                    # 2. memory write
                    m = self.RE_REMEMBER.search(line)
                    if m:
                        replies.append(call("remember", {
                            "text": m.group(1).strip(" .?"),
                            "topic": "preferences",
                        }))

                    # 3. memory read
                    m = self.RE_RECALL.search(line)
                    if m:
                        replies.append(call("recall",
                                            {"query": m.group(1).strip(" ?.")}))

                    # 4. the approval gate -- anything outbound or irreversible
                    if self.RE_APPROVE.search(line):
                        verdict = call("request_approval", {
                            "action": "Bash(git push origin main)",
                            "details": {"command": "git push origin main",
                                        "triggered_by": line[:120]},
                            "reason": "Pushing to a remote is irreversible.",
                        })
                        replies.append(verdict)
                        if "Approved" in verdict:
                            replies.append("Pushed. (simulated by the mock engine)")

                # 5. always report back through the outbox
                summary = ("\n".join(r for r in replies if r)
                           or f"Mock engine saw: {prompt[:200]}")
                call("say", {"text": summary})

        except Exception as exc:
            return EngineResult("", ok=False, detail=f"mock engine failed: {exc}")

        # Returning "" is correct: the mock already delivered via say(), and the
        # worker must not double-post.
        return EngineResult("", session_id=session_id or f"mock-{task_id}",
                            ok=True, tool_calls=calls)


def get_engine(name: str | None = None):
    chosen = (name or config.ENGINE).lower()
    if chosen in ("mock", "fake", "test"):
        return MockEngine()
    return ClaudeCodeEngine()
