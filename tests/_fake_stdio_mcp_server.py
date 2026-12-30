"""A launchable stdio MCP server stand-in for the worker-profile tests (#4106).

Standard library only, newline-delimited JSON-RPC 2.0 on stdin and stdout. It
refuses ``server/discover`` with method-not-found (so a client falls back to
``initialize``, as Claude Code 2.1.332 does), and answers ``initialize``,
``tools/list`` and ``tools/call``. Notifications get no reply. Run it as
``python tests/_fake_stdio_mcp_server.py``.
"""

from __future__ import annotations

import json
import sys
from typing import Final, TextIO

METHOD_NOT_FOUND: Final = -32601
TOOL_NAME: Final = "ping_strict"
TOOL_REPLY: Final = "pong"
SERVER_NAME: Final = "cw-fake-stdio"
_DEFAULT_PROTOCOL: Final = "2025-11-25"


def _result(method: str, params: dict[str, object]) -> dict[str, object] | None:
    """The result for *method*, or ``None`` when it is not supported."""
    if method == "initialize":
        version = params.get("protocolVersion", _DEFAULT_PROTOCOL)
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "0"},
        }
    if method == "tools/list":
        schema = {"type": "object", "properties": {}}
        tool = {"name": TOOL_NAME, "description": "Reply pong.", "inputSchema": schema}
        return {"tools": [tool]}
    if method == "tools/call":
        return {"content": [{"type": "text", "text": TOOL_REPLY}]}
    return None


def reply(message: dict[str, object]) -> dict[str, object] | None:
    """The response frame for one request frame; ``None`` for a notification."""
    if "id" not in message:
        return None
    method = str(message.get("method", ""))
    params = message.get("params")
    result = _result(method, params if isinstance(params, dict) else {})
    frame: dict[str, object] = {"jsonrpc": "2.0", "id": message["id"]}
    if result is None:
        frame["error"] = {"code": METHOD_NOT_FOUND, "message": f"no method {method}"}
    else:
        frame["result"] = result
    return frame


def serve(stdin: TextIO, stdout: TextIO) -> None:
    """Answer frames from *stdin* on *stdout* until end of input."""
    for line in stdin:
        if not line.strip():
            continue
        response = reply(json.loads(line))
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout)
