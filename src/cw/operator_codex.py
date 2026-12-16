"""Deliver a cw attention page to one loaded Codex App Server thread.

Use the experimental server queue even when the thread is idle. It dispatches
idle input automatically and cannot steer a turn that started after our read.
Each page owns one short-lived WebSocket, with no background subscription or
replay after an ambiguous failure.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from websockets.exceptions import WebSocketException
from websockets.sync.client import unix_connect

from cw import __version__

if TYPE_CHECKING:
    from websockets.sync.connection import Connection

_TIMEOUT = 5.0


def _request(
    connection: Connection, method: str, params: dict[str, object]
) -> dict[str, object]:
    # Only one call per method on this connection. Broadcast notifications
    # may arrive between a request and its reply, including queue updates.
    connection.send(json.dumps({"id": method, "method": method, "params": params}))
    deadline = time.monotonic() + _TIMEOUT
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        reply = json.loads(connection.recv(timeout=remaining))
        if isinstance(reply, dict) and "method" in reply and "id" not in reply:
            continue
        match reply:
            case {"id": request_id, "result": dict(result)} if (
                request_id == method and "error" not in reply
            ):
                return result
            case {"error": {"code": int(code)}}:
                error = f"Codex App Server rejected {method} (code {code})"
            case _:
                error = f"Invalid Codex App Server response to {method}"
        raise RuntimeError(error)


def _check_thread(connection: Connection, thread_id: str) -> None:
    _request(
        connection,
        "initialize",
        {
            "clientInfo": {"name": "cw", "title": "cw", "version": __version__},
            "capabilities": {"experimentalApi": True, "requestAttestation": False},
        },
    )
    connection.send(json.dumps({"method": "initialized"}))
    result = _request(connection, "thread/read", {"threadId": thread_id})
    match result.get("thread"):
        case {
            "id": target,
            "ephemeral": False,
            "status": {"type": "idle" | "active"},
        } if target == thread_id:
            return
    error = "Expected a loaded, persistent Codex thread (idle or active)"
    raise RuntimeError(error)


class CodexDelivery:
    """Queue pages only on the explicitly selected local socket and thread."""

    def __init__(self, socket_path: str, thread_id: str) -> None:
        if not Path(socket_path).is_absolute() or not thread_id.strip():
            error = "Codex delivery requires an absolute socket path and a thread ID"
            raise RuntimeError(error)
        self._socket_path = Path(socket_path)
        self._thread_id = thread_id

    def send(self, message: str) -> None:
        """Return only after Codex acknowledges the queued submission."""
        try:
            # The advertised Codex socket can be a symlink to a private socket.
            path = self._socket_path.resolve(strict=True)
            info = path.stat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                error = "Expected a Codex Unix socket owned by the current user"
                raise RuntimeError(error)
            with unix_connect(
                str(path), open_timeout=_TIMEOUT, close_timeout=1, compression=None
            ) as connection:
                _check_thread(connection, self._thread_id)
                client_id = str(uuid4())
                result = _request(
                    connection,
                    "thread/queue/add",
                    {
                        "threadId": self._thread_id,
                        "clientUserMessageId": client_id,
                        "input": [
                            {"type": "text", "text": message, "text_elements": []}
                        ],
                    },
                )
        except (OSError, ValueError, WebSocketException) as exc:
            error = (
                f"Codex delivery unconfirmed ({type(exc).__name__}), "
                "check the thread before retrying"
            )
            raise RuntimeError(error) from exc
        match result.get("queuedSubmission"):
            case {"id": str(item), "clientUserMessageId": ack} if (
                item and ack == client_id
            ):
                return
        error = "Codex did not acknowledge the page, check the thread before retrying"
        raise RuntimeError(error)

    def close(self) -> None:
        """Connections are already closed at the end of each send."""
