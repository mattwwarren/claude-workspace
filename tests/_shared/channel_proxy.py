"""Shared helpers for the channel-proxy tests (#3970, #3975, #3977).

A plain helper module, not a fixture module: the base and lifecycle test files
import these names explicitly. ``mcp`` and ``anyio`` imports stay function-local
so the module imports without the ``[mcp]`` extra.

- ``_make_test_config``, ``_noop_build_meta``, ``_make_channel_session_message``:
  the builders that used to live only in ``tests/test__events_channel_base.py``.
  They take a bare notification type and a pre-built dict, unlike the per-module
  private builders, which hardcode their own module's field names.
- ``run_with_client``: runs a proxy with an in-memory stdio client beside it,
  and fails if the proxy exits before the client script finishes.
- ``ProxyClient``: the stdio client end (handshake, next message, close stdin).
- ``_rpc``, ``_call_tool``: one JSON-RPC request, or one tool call, from the
  client end, returning its own reply.
- ``scripted_sse``: a fake ``sse_client`` driven by a list of steps.
- ``capture_sse_url``: records the URL the proxy connects to.
- ``record_sleeps``: records ``anyio.sleep`` delays without real waiting.
- ``LocalSseServer``: a real HTTP/SSE server on 127.0.0.1 that can be stopped
  and restarted on the same port, framed the way mcp's server frames events, and
  sending a new connection only what is published after it connects (live only,
  #3972).
- ``find_mount_app``, ``drive_sse_route``: drive one channel server's real SSE
  route (the ASGI app of its ``/sse`` ``Mount``) and return the body it sent;
  ``disconnect=True`` has the client go at once and waits for the route to end.
- ``LiveAsgiServer``: a real uvicorn server for a Starlette app on an
  ephemeral port, for the registry client and end-to-end proxy tests (#3979).
"""

from __future__ import annotations

import itertools
import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self, cast, override

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import ModuleType, TracebackType

    import pytest

    from cw._events_channel_base import ChannelProxyConfig

# Frames Claude Code 2.1.332 wrote to a proxy's stdin, captured verbatim: the
# server/discover probe, then the initialize fallback it sends once the probe
# is refused.
_CLIENT_FRAMES = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / ("claude_code_2.1.332_mcp_handshake.jsonl")
)
_CLIENT_TIMEOUT_SECONDS = 5.0
# How long a script may run on after the proxy returned (a final close_stdin).
_SCRIPT_GRACE_SECONDS = 1.0
# The whole of an SSE route drive: client script, disconnect, route return.
_ROUTE_DEADLINE_SECONDS = 10.0
# The client script's own budget inside an SSE route drive: shorter than the
# route deadline, so a hung client fails first and the route still disconnects.
_CLIENT_BUDGET_SECONDS = 5.0
# How long the broadcast marker may take to reach the route's body.
_DELIVERY_TIMEOUT_SECONDS = 5.0
# Ids for `_rpc` requests, clear of the ids in the captured handshake frames.
_REQUEST_IDS = itertools.count(10)


def _noop_build_meta(_data: dict[str, Any]) -> dict[str, str]:
    return {}


def _make_test_config(**overrides: Any) -> ChannelProxyConfig:
    from cw._events_channel_base import ChannelProxyConfig

    base: dict[str, Any] = {
        "server_name": "events-base-test-server",
        "default_base_url": "http://127.0.0.1:9099",
        "base_url_env": "_EVENTS_BASE_TEST_BASE_URL",
        "client_id_env": "_EVENTS_BASE_TEST_CLIENT_ID",
        "sse_path": "/sse/events-base-test/",
        "notification_type": "events-base-test-event",
        "build_meta": _noop_build_meta,
    }
    base.update(overrides)
    return ChannelProxyConfig(**base)


def _make_channel_session_message(
    notification_type: str,
    message_dict: dict[str, Any],
    *,
    logger: str = "cw-events-channel-base",
    title: str = "test-notification",
) -> Any:
    """Build a server-shaped SessionMessage for the generic base functions."""
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    data: dict[str, Any] = {
        "notification_type": notification_type,
        "message": json.dumps(message_dict),
        "title": title,
    }
    return SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": "info", "logger": logger, "data": data},
        )
    )


class ProxyClient:
    """The stdio client end of a proxy run: sends frames, reads replies."""

    def __init__(self, to_proxy: Any, from_proxy: Any) -> None:
        self._to_proxy = to_proxy
        self._from_proxy = from_proxy

    async def initialize(self) -> Any:
        """Send the captured ``initialize`` frame; return the reply message."""
        await self._to_proxy.send(_client_frame(1))
        return await self.next_message()

    async def initialized(self) -> None:
        """Send the captured ``notifications/initialized`` frame."""
        await self._to_proxy.send(_client_frame(2))

    async def handshake(self) -> Any:
        """``initialize`` then ``initialized``; returns the initialize reply."""
        reply = await self.initialize()
        await self.initialized()
        return reply

    async def send(self, session_msg: Any) -> None:
        await self._to_proxy.send(session_msg)

    async def next_message(self) -> Any:
        """Next message the proxy wrote to stdout, bounded by a deadline."""
        import anyio

        with anyio.fail_after(_CLIENT_TIMEOUT_SECONDS):
            return (await self._from_proxy.receive()).message

    def drain_nowait(self) -> list[Any]:
        """Every message already written and not yet read; never waits."""
        import anyio

        messages: list[Any] = []
        while True:
            try:
                messages.append(self._from_proxy.receive_nowait().message)
            except anyio.WouldBlock:
                return messages

    async def close_stdin(self) -> None:
        await self._to_proxy.aclose()


def _client_frame(index: int) -> Any:
    """One captured client frame: 0 discover, 1 initialize, 2 initialized."""
    from mcp import types
    from mcp.shared.message import SessionMessage

    line = _CLIENT_FRAMES.read_text(encoding="utf-8").splitlines()[index]
    return SessionMessage(message=types.jsonrpc_message_adapter.validate_json(line))


async def _rpc(
    client: ProxyClient, method: str, params: dict[str, Any], skipped: list[Any] | None
) -> Any:
    """Send one JSON-RPC request; return its reply, setting notifications aside."""
    from mcp import types
    from mcp.shared.message import SessionMessage

    request_id = next(_REQUEST_IDS)
    await client.send(
        SessionMessage(
            message=types.JSONRPCRequest(
                jsonrpc="2.0", id=request_id, method=method, params=params
            )
        )
    )
    while True:
        message = await client.next_message()
        if getattr(message, "id", None) == request_id:
            return message
        if skipped is not None:
            skipped.append(message)


async def _call_tool(
    client: ProxyClient, name: str, arguments: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Call a tool; return its parsed JSON text and its ``isError`` flag."""
    reply = await _rpc(
        client, "tools/call", {"name": name, "arguments": arguments}, skipped=None
    )
    result = reply.result
    parsed: dict[str, Any] = json.loads(result["content"][0]["text"])
    return parsed, bool(result.get("isError"))


def run_with_client(
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[], None],
    script: Callable[[ProxyClient], Awaitable[None]],
    *,
    deadline: float = 10.0,
) -> None:
    """Run *run* (a proxy call) with an in-memory stdio client driven by *script*.

    The deadline encloses the proxy's whole task group, so a proxy that fails to
    exit raises ``TimeoutError`` instead of hanging the suite. A proxy that exits
    before the script finishes raises ``AssertionError``: the rest of the script
    would be cancelled and its assertions silently skipped.
    """
    import anyio
    import mcp.server.stdio as stdio_mod

    finished = False

    @asynccontextmanager
    async def _fake_stdio_server() -> AsyncIterator[Any]:
        to_proxy, proxy_read = anyio.create_memory_object_stream[Any](1000)
        proxy_write, from_proxy = anyio.create_memory_object_stream[Any](1000)
        with to_proxy, proxy_read, proxy_write, from_proxy:
            client = ProxyClient(to_proxy, from_proxy)
            done = anyio.Event()

            async def _run_script() -> None:
                nonlocal finished
                await script(client)
                finished = True
                done.set()

            async with anyio.create_task_group() as tg:
                tg.start_soon(_run_script)
                try:
                    with anyio.fail_after(deadline):
                        yield proxy_read, proxy_write
                        with anyio.move_on_after(_SCRIPT_GRACE_SECONDS):
                            await done.wait()
                finally:
                    tg.cancel_scope.cancel()

    monkeypatch.setattr(stdio_mod, "stdio_server", _fake_stdio_server)
    run()
    if not finished:
        msg = "the proxy exited before the client script finished"
        raise AssertionError(msg)


@dataclass
class Fail:
    """A scripted attempt that raises on connect."""

    exc: BaseException


@dataclass
class Hang:
    """A scripted attempt that never finishes connecting."""


@dataclass
class Connect:
    """A scripted attempt that connects and reads from *read*."""

    read: Any


@dataclass
class ScriptedSse:
    steps: list[Fail | Hang | Connect]
    urls: list[str] = field(default_factory=list)
    calls: int = 0

    def next_step(self) -> Fail | Hang | Connect:
        # The last step repeats once the script is exhausted.
        index = min(self.calls, len(self.steps) - 1)
        self.calls += 1
        return self.steps[index]


def scripted_sse(
    monkeypatch: pytest.MonkeyPatch, steps: list[Fail | Hang | Connect]
) -> ScriptedSse:
    """Patch ``sse_client`` so each attempt follows the next step."""
    import anyio
    import mcp.client.sse as sse_mod

    script = ScriptedSse(steps=steps)

    @asynccontextmanager
    async def _fake_sse_client(url: str, **_kw: Any) -> AsyncIterator[Any]:
        script.urls.append(url)
        step = script.next_step()
        if isinstance(step, Fail):
            raise step.exc
        if isinstance(step, Hang):
            await anyio.sleep_forever()
        if isinstance(step, Connect):
            yield step.read, None

    monkeypatch.setattr(sse_mod, "sse_client", _fake_sse_client)
    return script


def capture_sse_url(monkeypatch: pytest.MonkeyPatch, run: Callable[[], None]) -> str:
    """Run the proxy against a fake upstream and return the URL it dialled.

    The fake upstream records the URL and then waits forever; the fake stdin
    closes once the URL has been recorded, which ends the proxy.
    """
    import anyio
    import mcp.client.sse as sse_mod

    urls: list[str] = []

    @asynccontextmanager
    async def _fake_sse_client(url: str, **_kw: Any) -> AsyncIterator[Any]:
        urls.append(url)
        await anyio.sleep_forever()
        yield None, None

    async def _close_after_connect(client: ProxyClient) -> None:
        with anyio.fail_after(_CLIENT_TIMEOUT_SECONDS):
            while not urls:
                await anyio.lowlevel.checkpoint()
        await client.close_stdin()

    monkeypatch.setattr(sse_mod, "sse_client", _fake_sse_client)
    run_with_client(monkeypatch, run, _close_after_connect)
    if not urls:
        msg = "the proxy never requested an SSE URL"
        raise AssertionError(msg)
    return urls[0]


def record_sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record every ``anyio.sleep`` delay, yielding to the loop without waiting."""
    import anyio

    real_sleep = anyio.sleep
    delays: list[float] = []

    async def _recorder(seconds: float) -> None:
        delays.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(anyio, "sleep", _recorder)
    return delays


class _Server(ThreadingHTTPServer):
    """A threading HTTP server that knows the LocalSseServer it serves."""

    def __init__(self, address: tuple[str, int], owner: LocalSseServer) -> None:
        self.owner = owner
        super().__init__(address, _Handler)


class _Handler(BaseHTTPRequestHandler):
    """Streams the server's framed event log to one connection."""

    protocol_version = "HTTP/1.0"

    @override
    def do_GET(self) -> None:
        owner = cast("_Server", self.server).owner
        # Fixed before the endpoint frame, so a connected client's start point
        # is settled and a later publish is always live for it.
        index = owner.note_connection(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(owner.endpoint_frame())
            self.wfile.flush()
            while True:
                frames = owner.frames_from(index)
                if frames is None:
                    return
                for frame in frames:
                    self.wfile.write(frame)
                    index += 1
                self.wfile.flush()
        except OSError:
            return

    @override
    def log_message(self, format: str, *args: Any) -> None:
        return


class LocalSseServer:
    """A stoppable SSE server whose log survives restarts, like the event bus.

    As the real servers do (#3972): a connection is sent no backlog, whatever
    its URL carries, and gets only what is published while it stays open.
    """

    def __init__(self) -> None:
        self.port = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._cond = threading.Condition()
        self._log: list[bytes] = []
        self._running = False
        self.connections = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def note_connection(self, path: str) -> int:
        """Count one connection; return the log index it is sent from.

        Always the end of the log: the URL, query included, never selects a
        backlog. ``path`` is kept so the handler call site stays unchanged.
        """
        del path
        with self._cond:
            self.connections += 1
            self._cond.notify_all()
            return len(self._log)

    def start(self) -> None:
        server = _Server(("127.0.0.1", self.port), self)
        server.daemon_threads = True
        self.port = server.server_address[1]
        self._server = server
        self._running = True
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._running = False
            self._cond.notify_all()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
            # A hung server thread would otherwise pass the test silently (#4350).
            assert not self._thread.is_alive()
        self._server = None
        self._thread = None

    def endpoint_frame(self) -> bytes:
        return b"event: endpoint\ndata: /messages/?session_id=test\n\n"

    def frames_from(self, index: int) -> list[bytes] | None:
        """Frames at or after *index*, waiting for new ones; None once stopped."""
        with self._cond:
            while self._running and index >= len(self._log):
                self._cond.wait(timeout=0.05)
            if not self._running:
                return None
            return list(self._log[index:])

    def publish(
        self, message: dict[str, Any], *, notification_type: str, offset: int
    ) -> None:
        """Append one event framed exactly as the real server frames it."""
        from cw._events_channel_base import build_server_notification

        envelope = {
            "notification_type": notification_type,
            "message": json.dumps(message),
            "title": "test-notification",
            "offset": offset,
        }
        payload = build_server_notification("local-sse", envelope).message
        body = payload.model_dump_json(by_alias=True, exclude_unset=True)
        frame = f"event: message\ndata: {body}\n\n".encode()
        with self._cond:
            self._log.append(frame)
            self._cond.notify_all()


class LiveAsgiServer:
    """A real uvicorn server for an ASGI *app* on an ephemeral 127.0.0.1 port.

    Runs in a daemon thread (uvicorn installs no signal handlers off the main
    thread). Use as a context manager; ``base_url`` is valid inside it (#3979).
    """

    def __init__(self, app: Any, *, log_level: str = "warning") -> None:
        self._app = app
        self._log_level = log_level
        self._server: Any = None
        self._thread: threading.Thread | None = None
        self.port = 0

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> Self:
        import socket
        import time

        import uvicorn

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        # ws="none": these servers speak HTTP/SSE only. The default "auto" imports
        # websockets.legacy, which warns, and -W error (#4350) then kills the
        # server thread before it starts.
        config = uvicorn.Config(
            self._app, log_level=self._log_level, lifespan="off", ws="none"
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + _CLIENT_TIMEOUT_SECONDS
        while not self._server.started:
            if time.monotonic() > deadline:
                msg = "uvicorn did not start"
                raise AssertionError(msg)
            time.sleep(0.01)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(_CLIENT_TIMEOUT_SECONDS)
            # A hung server thread would otherwise pass the test silently (#4350).
            assert not self._thread.is_alive()


def find_mount_app(routes: Sequence[Any], path: str) -> Callable[..., Awaitable[None]]:
    """Return the ASGI app of the ``Mount`` at *path*, narrowed by ``isinstance``."""
    from starlette.routing import Mount

    for route in routes:
        if isinstance(route, Mount) and route.path == path:
            return cast("Callable[..., Awaitable[None]]", route.app)
    msg = f"no Mount at {path!r} in {[getattr(r, 'path', r) for r in routes]}"
    raise AssertionError(msg)


class _CapturedFailure:
    """Hold an ``Exception`` raised in the block so it can be re-raised later.

    Cancellation (a ``BaseException``) and exit signals pass through untouched.
    """

    def __init__(self) -> None:
        self.exc: Exception | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        if isinstance(exc, Exception):
            self.exc = exc
            return True
        return False


async def run_sse_route(
    route_app: Callable[..., Awaitable[None]],
    scope: dict[str, Any],
    send: Callable[[dict[str, Any]], Awaitable[None]],
    client: Callable[[], Awaitable[None]],
    *,
    deadline: float = _ROUTE_DEADLINE_SECONDS,
) -> None:
    """Run a real SSE route beside *client*, then end it by ``http.disconnect``.

    The route is never cancelled: cancelling its task group leaks the two memory
    streams mcp's ``connect_sse`` owns, which only close when the route returns
    by itself (#4350). So a client failure (a failed assertion, a delivery
    timeout) is captured inside the task group, the disconnect is signalled
    anyway, the route is given the *deadline* to finish, and the original
    exception is re-raised once the group has exited, so the test reports the
    real failure and no stream warning follows it into a later test.
    """
    import anyio

    finished = anyio.Event()
    captured = _CapturedFailure()

    async def _receive() -> dict[str, Any]:
        await finished.wait()
        return {"type": "http.disconnect"}

    # The client gets its own budget, shorter than the route's, so a hung client
    # fails inside the group and the disconnect still ends the route (#4350).
    with anyio.move_on_after(deadline) as budget:
        async with anyio.create_task_group() as tg:
            tg.start_soon(route_app, scope, _receive, send)
            async with captured:
                with anyio.fail_after(_CLIENT_BUDGET_SECONDS):
                    await client()
            finished.set()
    if captured.exc is not None:
        raise captured.exc
    if budget.cancelled_caught:
        msg = f"the SSE route did not finish within {deadline}s"
        raise TimeoutError(msg)


def drive_sse_route(
    route_app: Callable[..., Awaitable[None]],
    *,
    query_string: bytes,
    broadcast_after_subscribe: Callable[[], bytes],
    patch_subscribe: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    path: str = "/sse/",
    disconnect: bool = False,
) -> bytes:
    """Connect to a real SSE route, broadcast once subscribed, return the body.

    With *disconnect*, ``receive`` reports ``http.disconnect`` at once and the
    helper only waits for the route to return by itself: nothing is broadcast
    and no marker is awaited (#3979, the disconnect teardown).

    ``route_app`` is the ASGI app of the server's ``/sse`` ``Mount`` (the real
    ``_sse_asgi``, through ``connect_sse``). ``patch_subscribe`` is the server
    module: its ``subscribe`` and its ``_bus.subscribe`` are both wrapped in a
    spy that fires once the route has subscribed, so a route that went back to
    replaying (which calls the bus's own subscribe) still reaches the caller's
    history assertion instead of timing out. ``broadcast_after_subscribe``
    broadcasts one event and returns a marker the body must contain; the helper
    waits for it, then ends the route with ``http.disconnect``, also when the
    broadcast raises or the marker never arrives (``run_sse_route``): the route
    is never cancelled, because that leaks the two memory streams mcp's
    ``connect_sse`` owns (#4350).
    """
    import queue

    import anyio

    body: list[bytes] = []
    subscribed = anyio.Event()
    delivered = anyio.Event()
    marker: list[bytes] = []

    real_subscribe = patch_subscribe._bus.subscribe

    def _subscribe() -> queue.SimpleQueue[dict[str, Any]]:
        q = real_subscribe()
        subscribed.set()
        return q

    monkeypatch.setattr(patch_subscribe, "subscribe", _subscribe)
    monkeypatch.setattr(patch_subscribe._bus, "subscribe", _subscribe)

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "root_path": "",
        "query_string": query_string,
        "headers": [],
    }

    async def _disconnected() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    async def _send(message: dict[str, Any]) -> None:
        chunk = message.get("body")
        if isinstance(chunk, bytes):
            body.append(chunk)
            if marker and marker[0] in chunk:
                delivered.set()

    async def _client() -> None:
        await subscribed.wait()
        marker.append(broadcast_after_subscribe())
        with anyio.fail_after(_DELIVERY_TIMEOUT_SECONDS):
            await delivered.wait()

    async def _run() -> None:
        if disconnect:
            # Ending the route by disconnect (not by cancelling its task group)
            # lets mcp close the streams it owns; a cancel leaked two (#4350).
            with anyio.fail_after(_ROUTE_DEADLINE_SECONDS):
                await route_app(scope, _disconnected, _send)
            return
        await run_sse_route(route_app, scope, _send, _client)

    anyio.run(_run)
    return b"".join(body)
