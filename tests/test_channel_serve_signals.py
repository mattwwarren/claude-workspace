"""Real ``serve`` subprocess: SIGTERM/SIGINT must stop the channel servers (#4030).

Before the fix, once an SSE client had connected (or departed), uvicorn's
graceful shutdown waited forever on the stuck ASGI call and the process ignored
the signal. Each case starts a real ``cw ... serve`` process, drives an SSE
client through an MCP ``initialize`` round trip (so the session is known to be
running), sends the signal(s), and asserts the process exits within
``STOP_TIMEOUT``.

The client POSTs to the ``/messages/`` route that is actually mounted, not to
the advertised endpoint: on the pr and queue streams the advertised
``/sse/messages`` path is swallowed by ``Mount("/sse")`` (#4144).

Marked ``integration``: it launches real ``cw`` servers, so it is excluded from
unit runs (``addopts = -m 'not integration'``) and runs in CI gate 11.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
from http import HTTPStatus
from pathlib import Path
from typing import NamedTuple

import pytest

pytest.importorskip("starlette", reason="requires mcp extras")
pytest.importorskip("mcp", reason="requires mcp extras")
pytest.importorskip("sse_starlette", reason="requires mcp extras")

from cw.cw_operator_events_channel import CONFIG as _OPERATOR_CONFIG
from cw.cw_pr_events_channel import _CONFIG as _PR_CONFIG
from cw.cw_queue_events_channel import _CONFIG as _QUEUE_CONFIG
from tests._shared.workflow_text import _SRC_ROOT

pytestmark = pytest.mark.integration

_STARTUP_TIMEOUT = 30.0
_STOP_TIMEOUT = 10.0
_HANDSHAKE_TIMEOUT = 10.0
_ENDPOINT_RE = re.compile(
    rb"event: endpoint\r?\ndata: [^\r\n]*session_id=([0-9a-f]+)\r?\n"
)
_DATA_RE = re.compile(rb"data: (\{[^\r\n]*\})\r?\n")
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "cw-signal-test", "version": "0"},
    },
}

_PR = ("pr-channel", "serve", "--allow-unsigned")
_QUEUE = ("queue-channel", "serve")


def _spare_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class _SseClient:
    """Raw-socket SSE client: opens the stream, then runs the MCP handshake."""

    def __init__(self, port: int, path: str, post_path: str) -> None:
        self._port = port
        self._post_path = post_path
        self._buf = b""
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self._sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                "Accept: text/event-stream\r\n\r\n"
            ).encode()
        )

    def _read_until(
        self, pattern: re.Pattern[bytes], deadline: float
    ) -> re.Match[bytes]:
        while True:
            found = pattern.search(self._buf)
            if found is not None:
                return found
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                message = f"timed out waiting on the SSE stream: {self._buf!r}"
                raise AssertionError(message)
            self._sock.settimeout(remaining)
            chunk = self._sock.recv(4096)
            if not chunk:
                message = f"SSE stream closed early: {self._buf!r}"
                raise AssertionError(message)
            self._buf += chunk

    def _post_initialize(self, session_id: str) -> None:
        connection = http.client.HTTPConnection(
            "127.0.0.1", self._port, timeout=_HANDSHAKE_TIMEOUT
        )
        try:
            connection.request(
                "POST",
                f"{self._post_path}?session_id={session_id}",
                body=json.dumps(_INITIALIZE),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            if response.status != HTTPStatus.ACCEPTED:
                message = (
                    f"initialize POST returned {response.status}: {response.read()!r}"
                )
                raise AssertionError(message)
        finally:
            connection.close()

    def handshake(self) -> None:
        """Run the MCP ``initialize`` round trip; return once its result arrives."""
        deadline = time.monotonic() + _HANDSHAKE_TIMEOUT
        session_id = self._read_until(_ENDPOINT_RE, deadline).group(1).decode()
        self._post_initialize(session_id)
        while True:
            found = self._read_until(_DATA_RE, deadline)
            reply = json.loads(found.group(1))
            if reply.get("id") == _INITIALIZE["id"] and "result" in reply:
                return
            self._buf = self._buf[found.end() :]

    def close(self) -> None:
        self._sock.close()


def _start_server(
    args: tuple[str, ...], port: int, home: Path
) -> subprocess.Popen[bytes]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "PYTHONPATH": str(_SRC_ROOT),
    }
    return subprocess.Popen(
        [sys.executable, "-m", "cw", *args, "--port", str(port)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


def _wait_listening(proc: subprocess.Popen[bytes], port: int) -> None:
    deadline = time.monotonic() + _STARTUP_TIMEOUT
    while True:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else b""
            pytest.fail(
                f"server exited during startup: {out.decode(errors='replace')[-2000:]}"
            )
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
        except OSError:
            if time.monotonic() > deadline:
                proc.kill()
                pytest.fail("server did not start listening within the deadline")
            time.sleep(0.05)
        else:
            return


def _kill_and_collect(proc: subprocess.Popen[bytes]) -> str:
    """Kill *proc* if it is still running and return the tail of its output."""
    proc.kill()
    out, _ = proc.communicate()
    return out.decode(errors="replace")[-2000:]


def _stop(proc: subprocess.Popen[bytes], signals: tuple[signal.Signals, ...]) -> None:
    if proc.poll() is not None:
        # A server that died by itself must not count as one that stopped.
        pytest.fail(
            f"server exited before any signal (returncode {proc.returncode}); "
            f"output tail: {_kill_and_collect(proc)}"
        )
    for sig in signals:
        if proc.poll() is None:
            proc.send_signal(sig)
    try:
        proc.communicate(timeout=_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        pytest.fail(
            "server ignored the stop signal(s) "
            f"{[s.name for s in signals]}; output tail: {_kill_and_collect(proc)}"
        )


class _Route(NamedTuple):
    """One SSE route: where the client GETs the stream and where it POSTs."""

    sse_path: str
    post_path: str
    query: str = ""


_MESSAGES_PATH = "/messages/"
_PR_ROUTE = _Route(_PR_CONFIG.sse_path, _MESSAGES_PATH)
_QUEUE_ROUTE = _Route(_QUEUE_CONFIG.sse_path, _MESSAGES_PATH)
_OPERATOR_ROUTE = _Route(_OPERATOR_CONFIG.sse_path, "/messages/operator/")

# (id prefix, server args, route)
_ROUTES: list[tuple[str, tuple[str, ...], _Route]] = [
    ("pr", _PR, _PR_ROUTE),
    ("queue", _QUEUE, _QUEUE_ROUTE),
    ("queue-operator", _QUEUE, _OPERATOR_ROUTE),
    # The cw-operator proxy's connection (#3979): a registry entry per connection.
    (
        "queue-operator-conn",
        _QUEUE,
        _OPERATOR_ROUTE._replace(query="?connection_id=conn-4030abcd"),
    ),
]
_SERVERS: list[tuple[str, tuple[str, ...]]] = [("pr", _PR), ("queue", _QUEUE)]
_SINGLE: list[tuple[str, tuple[signal.Signals, ...]]] = [
    ("SIGTERM", (signal.SIGTERM,)),
    ("SIGINT", (signal.SIGINT,)),
]
_DOUBLE: tuple[str, tuple[signal.Signals, ...]] = (
    "double-SIGINT",
    (signal.SIGINT, signal.SIGINT),
)

# (case id, server args, route or None for no client, disconnect_before_signal,
# signals)
_Case = tuple[str, tuple[str, ...], _Route | None, bool, tuple[signal.Signals, ...]]
_CASES: list[_Case] = (
    [
        (f"{name}-noclient-{sig_id}", args, None, False, sigs)
        for name, args in _SERVERS
        for sig_id, sigs in _SINGLE
    ]
    + [
        (f"{name}-connected-{sig_id}", args, route, False, sigs)
        for name, args, route in _ROUTES
        for sig_id, sigs in [*_SINGLE, _DOUBLE]
    ]
    + [
        (f"{name}-departed-{sig_id}", args, route, True, sigs)
        for name, args, route in _ROUTES
        for sig_id, sigs in _SINGLE
    ]
)


@pytest.mark.parametrize(
    ("args", "route", "disconnect_before_signal", "signals"),
    [pytest.param(a, r, d, g, id=i) for i, a, r, d, g in _CASES],
)
def test_serve_stops_on_signal(
    args: tuple[str, ...],
    route: _Route | None,
    disconnect_before_signal: bool,
    signals: tuple[signal.Signals, ...],
    tmp_path: Path,
) -> None:
    port = _spare_port()
    proc = _start_server(args, port, tmp_path)
    client: _SseClient | None = None
    try:
        _wait_listening(proc, port)
        if route is not None:
            client = _SseClient(port, route.sse_path + route.query, route.post_path)
            try:
                client.handshake()
            except (AssertionError, OSError, http.client.HTTPException) as exc:
                pytest.fail(
                    f"MCP handshake failed: {exc}; "
                    f"server output tail: {_kill_and_collect(proc)}"
                )
            if disconnect_before_signal:
                client.close()
                client = None
        _stop(proc, signals)
    finally:
        if client is not None:
            client.close()
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
