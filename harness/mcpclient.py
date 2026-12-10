"""A ~70-line MCP client over stdio.

Used by the mock engine and the smoke test to talk to harness.mcp_server the
same way Claude Code does. Having a client of our own means the MCP server is
covered by tests even when no model is available.
"""
import json
import subprocess
import sys
from pathlib import Path


class MCPClient:
    def __init__(self, argv: list[str], env: dict | None = None,
                 cwd: str | Path | None = None):
        self.proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, env=env, cwd=str(cwd) if cwd else None,
        )
        self._id = 0

    def _rpc(self, method: str, params: dict | None = None, notify: bool = False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self._id += 1
            msg["id"] = self._id
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()
        if notify:
            return None
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP server closed the connection")
            resp = json.loads(line)
            if resp.get("id") == msg["id"]:
                if "error" in resp:
                    raise RuntimeError(resp["error"].get("message", "mcp error"))
                return resp.get("result")

    def initialize(self) -> dict:
        result = self._rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "harness-mock-client", "version": "1.0.0"},
        })
        self._rpc("notifications/initialized", {}, notify=True)
        return result

    def list_tools(self) -> list[dict]:
        return self._rpc("tools/list")["tools"]

    def call(self, name: str, arguments: dict | None = None) -> str:
        result = self._rpc("tools/call",
                           {"name": name, "arguments": arguments or {}})
        parts = [c.get("text", "") for c in result.get("content", [])]
        return "\n".join(parts)

    def close(self) -> None:
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()

    def __enter__(self):
        self.initialize()
        return self

    def __exit__(self, *exc):
        self.close()
        return False
