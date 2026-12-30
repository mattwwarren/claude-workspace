"""In-process session-end tests for the three channel SSE routes (#4030).

Drives the real ``SseServerTransport`` and the real route apps of the queue,
pr and operator channels. A departed client (``http.disconnect``) or an exit
signal (``AppStatus.should_exit``, the in-process stand-in for uvicorn's
SIGTERM/SIGINT path) must end the ASGI call promptly, and the subscriber must
be released in the ``finally``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

pytest.importorskip("starlette", reason="requires mcp extras")
pytest.importorskip("mcp", reason="requires mcp extras")
pytest.importorskip("sse_starlette", reason="requires mcp extras")

import anyio
from sse_starlette.sse import AppStatus

from cw import cw_operator_events as _operator_mod
from cw import cw_pr_events_server as _pr_mod
from cw import cw_queue_events_server as _queue_mod
from cw.cw_operator_events_channel import CONFIG as _OPERATOR_CONFIG
from cw.cw_pr_events_channel import _CONFIG as _PR_CONFIG
from cw.cw_queue_events_channel import _CONFIG as _QUEUE_CONFIG
from cw.subscription_registry import SubscriptionRegistry
from tests._shared.channel_proxy import find_mount_app

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from cw._events_channel_base import ChannelProxyConfig


def _pr_routes(
    _monkeypatch: pytest.MonkeyPatch, _registry: SubscriptionRegistry | None
) -> Sequence[Any]:
    return _pr_mod.make_app(allow_unsigned=True).routes


def _queue_routes(
    monkeypatch: pytest.MonkeyPatch, _registry: SubscriptionRegistry | None
) -> Sequence[Any]:
    monkeypatch.setattr(_queue_mod, "_start_poller", lambda: None)
    return _queue_mod.make_app().routes


def _operator_routes(
    _monkeypatch: pytest.MonkeyPatch, registry: SubscriptionRegistry | None
) -> Sequence[Any]:
    return _operator_mod.build_operator_routes(
        registry if registry is not None else SubscriptionRegistry()
    )


class _Channel(NamedTuple):
    module: Any
    config: ChannelProxyConfig
    routes_factory: Callable[
        [pytest.MonkeyPatch, SubscriptionRegistry | None], Sequence[Any]
    ]


_OPERATOR = "operator"
_CHANNELS = {
    "pr": _Channel(_pr_mod, _PR_CONFIG, _pr_routes),
    "queue": _Channel(_queue_mod, _QUEUE_CONFIG, _queue_routes),
    _OPERATOR: _Channel(_operator_mod, _OPERATOR_CONFIG, _operator_routes),
}


def _sse_app(
    channel: str,
    monkeypatch: pytest.MonkeyPatch,
    registry: SubscriptionRegistry | None = None,
) -> Any:
    """Return the ASGI SSE app for *channel*; an unknown name raises.

    *registry* is the operator route's connection registry; the other channels
    ignore it.
    """
    entry = _CHANNELS[channel]
    # The proxy dials ``sse_path`` with a trailing slash; a ``Mount`` has none.
    return find_mount_app(
        entry.routes_factory(monkeypatch, registry),
        entry.config.sse_path.rstrip("/"),
    )


def _scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [],
    }


@pytest.fixture(autouse=True)
def _reset_state() -> Any:
    AppStatus.should_exit = False
    for entry in _CHANNELS.values():
        with entry.module._lock:
            entry.module._subscribers.clear()
    yield
    AppStatus.should_exit = False
    for entry in _CHANNELS.values():
        with entry.module._lock:
            entry.module._subscribers.clear()


def _signal_on_endpoint(
    established: anyio.Event,
) -> Callable[[dict[str, Any]], Awaitable[None]]:
    """An ASGI ``send`` that sets *established* on the SSE endpoint frame.

    The route has subscribed before that frame, and the SSE response is running,
    so an exit signal set afterwards has to be noticed by sse-starlette's
    shutdown watcher rather than by its check on entry.
    """

    async def _send(message: dict[str, Any]) -> None:
        if b"event: endpoint" in message.get("body", b""):
            established.set()

    return _send


class TestSessionEndsOnDeparture:
    @pytest.mark.parametrize("channel", _CHANNELS)
    def test_departed_client_ends_handler_without_any_event(
        self, channel: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _sse_app(channel, monkeypatch)
        mod = _CHANNELS[channel].module
        established = anyio.Event()
        subscriber_counts: list[int] = []

        async def _receive() -> dict[str, Any]:
            await established.wait()
            subscriber_counts.append(len(mod._subscribers))
            return {"type": "http.disconnect"}

        async def _run() -> None:
            with anyio.fail_after(5):
                await app(
                    _scope(f"/{channel}"), _receive, _signal_on_endpoint(established)
                )

        anyio.run(_run)
        assert subscriber_counts == [1]
        assert len(mod._subscribers) == 0


class TestSessionEndsOnExitSignal:
    @pytest.mark.parametrize("channel", _CHANNELS)
    def test_exit_signal_ends_handler_with_connected_client(
        self, channel: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _sse_app(channel, monkeypatch)
        mod = _CHANNELS[channel].module
        established = anyio.Event()
        send = _signal_on_endpoint(established)

        async def _receive() -> dict[str, Any]:
            await anyio.sleep_forever()
            raise AssertionError  # unreachable

        async def _run() -> None:
            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(app, _scope(f"/{channel}"), _receive, send)
                    await established.wait()
                    AppStatus.should_exit = True

        anyio.run(_run)
        assert len(mod._subscribers) == 0


class TestOperatorConnectionEndsSession:
    """The cw-operator route with ``?connection_id=`` (#3979) ends the same way.

    The per-connection registry entry is created when the stream opens and must
    be removed when the session ends, both on departure and on an exit signal.
    """

    _CONNECTION_ID = "conn-4030abcd"

    def _connection_scope(self) -> dict[str, Any]:
        scope = _scope(f"/{_OPERATOR}")
        scope["query_string"] = f"connection_id={self._CONNECTION_ID}".encode()
        return scope

    def test_departed_connection_is_released(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry = SubscriptionRegistry()
        app = _sse_app(_OPERATOR, monkeypatch, registry)
        mod = _CHANNELS[_OPERATOR].module
        established = anyio.Event()
        registered: list[bool] = []

        async def _receive() -> dict[str, Any]:
            await established.wait()
            registered.append(registry.get(self._CONNECTION_ID) is not None)
            return {"type": "http.disconnect"}

        async def _run() -> None:
            with anyio.fail_after(5):
                await app(
                    self._connection_scope(),
                    _receive,
                    _signal_on_endpoint(established),
                )

        anyio.run(_run)
        assert registered == [True]
        assert len(mod._subscribers) == 0
        assert registry.get(self._CONNECTION_ID) is None

    def test_exit_signal_releases_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry = SubscriptionRegistry()
        app = _sse_app(_OPERATOR, monkeypatch, registry)
        mod = _CHANNELS[_OPERATOR].module
        established = anyio.Event()
        send = _signal_on_endpoint(established)
        registered: list[bool] = []

        async def _receive() -> dict[str, Any]:
            await anyio.sleep_forever()
            raise AssertionError  # unreachable

        async def _run() -> None:
            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(app, self._connection_scope(), _receive, send)
                    await established.wait()
                    registered.append(registry.get(self._CONNECTION_ID) is not None)
                    AppStatus.should_exit = True

        anyio.run(_run)
        assert registered == [True]
        assert len(mod._subscribers) == 0
        assert registry.get(self._CONNECTION_ID) is None
