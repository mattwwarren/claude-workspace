"""Real ``serve`` subprocess: SIGTERM/SIGINT must stop the channel servers (#4030).

Before the fix, once an SSE client had connected (or departed), uvicorn's
graceful shutdown waited forever on the stuck ASGI call and the process ignored
the signal. Each case starts a real ``cw ... serve`` process, drives an SSE
client to a known-live state, sends the signal(s), and asserts the process
exits within ``STOP_TIMEOUT``.

Marked ``integration``: it launches real ``cw`` servers, so it is excluded from
unit runs (``addopts = -m 'not integration'``) and runs in CI gate 11.
"""

from __future__ import annotations

import os
import re
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip("starlette", reason="requires mcp extras")
pytest.importorskip("mcp", reason="requires mcp extras")
pytest.importorskip("sse_starlette", reason="requires mcp extras")

pytestmark = pytest.mark.integration

_SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
_STARTUP_TIMEOUT = 30.0
_STOP_TIMEOUT = 10.0
_ENDPOINT_RE = re.compile(rb"event: endpoint\r?\ndata: ([^\r\n]+)\r?\n")
_SETTLE_SECONDS = 0.5

_PR = ("pr-channel", "serve", "--allow-unsigned")
_QUEUE = ("queue-channel", "serve")


def _spare_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class _SseClient:
    """Raw-socket SSE client: opens the stream, then runs the MCP handshake."""

    def __init__(self, port: int, path: str) -> None:
        self._port = port
        self._buf = b""
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self._sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                "Accept: text/event-stream\r\n\r\n"
            ).encode()
        )

    def _read_until(self, pattern: bytes | re.Pattern[bytes]) -> re.Match[bytes]:
        while True:
            if isinstance(pattern, bytes):
                found = re.search(re.escape(pattern), self._buf)
            else:
                found = pattern.search(self._buf)
            if found is not None:
                return found
            chunk = self._sock.recv(4096)
            if not chunk:
                message = f"SSE stream closed early: {self._buf!r}"
                raise AssertionError(message)
            self._buf += chunk

    def wait_subscribed(self) -> None:
        """Wait for the stream's endpoint event, then settle so the handler subscribes.

        The MCP handshake (POST to the advertised endpoint) is not used: on the
        pr/queue servers the advertised ``/sse/messages`` path is swallowed by
        ``Mount("/sse")`` and the POST never completes. The handler subscribes
        right after the stream opens, so the settle is the readiness barrier.
        """
        self._read_until(_ENDPOINT_RE)
        time.sleep(_SETTLE_SECONDS)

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


def _stop(proc: subprocess.Popen[bytes], signals: tuple[signal.Signals, ...]) -> None:
    for sig in signals:
        if proc.poll() is None:
            proc.send_signal(sig)
    try:
        out, _ = proc.communicate(timeout=_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        pytest.fail(
            "server ignored the stop signal(s) "
            f"{[s.name for s in signals]}; output tail: "
            f"{out.decode(errors='replace')[-2000:]}"
        )


# (id prefix, server args, SSE path)
_ROUTES: list[tuple[str, tuple[str, ...], str]] = [
    ("pr", _PR, "/sse/"),
    ("queue", _QUEUE, "/sse/"),
    ("queue-operator", _QUEUE, "/sse/operator/"),
    # The cw-operator proxy's connection (#3979): a registry entry per connection.
    ("queue-operator-conn", _QUEUE, "/sse/operator/?connection_id=conn-4030abcd"),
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

# (case id, server args, SSE path or None for no client, client state, signals)
_Case = tuple[str, tuple[str, ...], str | None, str, tuple[signal.Signals, ...]]
_CASES: list[_Case] = (
    [
        (f"{name}-noclient-{sig_id}", args, None, "none", sigs)
        for name, args in _SERVERS
        for sig_id, sigs in _SINGLE
    ]
    + [
        (f"{name}-connected-{sig_id}", args, path, "connected", sigs)
        for name, args, path in _ROUTES
        for sig_id, sigs in [*_SINGLE, _DOUBLE]
    ]
    + [
        (f"{name}-departed-{sig_id}", args, path, "departed", sigs)
        for name, args, path in _ROUTES
        for sig_id, sigs in _SINGLE
    ]
)


@pytest.mark.parametrize(
    ("args", "path", "state", "signals"),
    [pytest.param(a, p, s, g, id=i) for i, a, p, s, g in _CASES],
)
def test_serve_stops_on_signal(
    args: tuple[str, ...],
    path: str | None,
    state: str,
    signals: tuple[signal.Signals, ...],
    tmp_path: Path,
) -> None:
    port = _spare_port()
    proc = _start_server(args, port, tmp_path)
    client: _SseClient | None = None
    try:
        _wait_listening(proc, port)
        if path is not None:
            client = _SseClient(port, path)
            client.wait_subscribed()
            if state == "departed":
                client.close()
                client = None
        _stop(proc, signals)
    finally:
        if client is not None:
            client.close()
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
