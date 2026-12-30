"""Queue operator attention on a specific local OpenCode v2 session."""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
from http import HTTPStatus

_SERVER = re.compile(r"http://(127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/?")
_MAX_PORT = 65535
_MAX_REPLY = 1024 * 1024


class OpenCodeDelivery:
    """One direct POST per page. Never follow redirects or retry ambiguous writes."""

    def __init__(self, server: str, session_id: str) -> None:
        target = _SERVER.fullmatch(server)
        if not target or not 0 < int(target[2]) <= _MAX_PORT:
            detail = "OpenCode requires a loopback HTTP URL like http://127.0.0.1:4096"
            raise RuntimeError(detail)
        if not re.fullmatch(r"ses[A-Za-z0-9_-]+", session_id):
            detail = "Expected an OpenCode session ID starting with ses"
            raise RuntimeError(detail)
        password = os.environ.get("OPENCODE_SERVER_PASSWORD")
        if not password:
            detail = (
                "Set OPENCODE_SERVER_PASSWORD to the local OpenCode server password"
            )
            raise RuntimeError(detail)
        self._auth = base64.b64encode(f"opencode:{password}".encode()).decode()
        self._session_id = session_id
        # Pin localhost to loopback instead of resolving it through DNS.
        host = "::1" if target[1] == "[::1]" else "127.0.0.1"
        self._connection = http.client.HTTPConnection(host, int(target[2]), timeout=10)

    def send(self, message: str) -> None:
        """Acknowledge only a queued user input for the requested session."""
        body = json.dumps({"text": message, "delivery": "queue", "resume": True})
        headers = {
            "Authorization": f"Basic {self._auth}",
            "Content-Type": "application/json",
        }
        try:
            self._connection.request(
                "POST", f"/api/session/{self._session_id}/prompt", body, headers
            )
            response = self._connection.getresponse()
            if response.status != HTTPStatus.OK:
                detail = f"OpenCode rejected the prompt (HTTP {response.status})"
                raise RuntimeError(detail)
            reply = json.loads(response.read(_MAX_REPLY))
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            detail = "OpenCode delivery uncertain. Check the session before restarting."
            raise RuntimeError(detail) from None
        finally:
            self.close()

        match reply:
            case {"data": {"sessionID": sid, "delivery": "queue", "type": "user"}} if (
                sid == self._session_id
            ):
                return
        detail = "OpenCode did not confirm queueing the prompt in the selected session"
        raise RuntimeError(detail)

    def close(self) -> None:
        self._connection.close()
