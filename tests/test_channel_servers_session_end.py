"""In-process session-end tests for the three channel SSE routes (#4030).

Drives the real ``SseServerTransport`` and the real route apps of the queue,
pr and operator channels. A departed client (``http.disconnect``) or an exit
signal (``AppStatus.should_exit``, the in-process stand-in for uvicorn's
SIGTERM/SIGINT path) must end the ASGI call promptly, and the subscriber must
be released in the ``finally``.
"""

from __future__ import annotations

import queue
from typing import Any

import pytest

pytest.importorskip("starlette", reason="requires mcp extras")
pytest.importorskip("mcp", reason="requires mcp extras")
pytest.importorskip("sse_starlette", reason="requires mcp extras")

import anyio
from sse_starlette.sse import AppStatus
from starlette.routing import Mount

from cw import cw_operator_events as _operator_mod
from cw import cw_pr_events_server as _pr_mod
from cw import cw_queue_events_server as _queue_mod
from cw.subscription_registry import SubscriptionRegistry

_CHANNELS = ("pr", "queue", "operator")
_MODULES: dict[str, Any] = {
    "pr": _pr_mod,
    "queue": _queue_mod,
    "operator": _operator_mod,
}


def _sse_app(channel: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Return the ASGI SSE app for *channel*, narrowed by ``isinstance(Mount)``."""
    if channel == "operator":
        routes: list[Any] = list(
            _operator_mod.build_operator_routes(SubscriptionRegistry())
        )
        path = "/sse/operator"
    elif channel == "queue":
        monkeypatch.setattr(_queue_mod, "_start_poller", lambda: None)
        routes = list(_queue_mod.make_app().routes)
        path = "/sse"
    else:
        routes = list(_pr_mod.make_app(allow_unsigned=True).routes)
        path = "/sse"
    for route in routes:
        if isinstance(route, Mount) and route.path == path:
            return route.app
    message = f"no Mount at {path} for {channel}"
    raise AssertionError(message)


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
    for mod in _MODULES.values():
        with mod._lock:
            mod._subscribers.clear()
    yield
    AppStatus.should_exit = False
    for mod in _MODULES.values():
        with mod._lock:
            mod._subscribers.clear()


def _instrument_subscribe(
    mod: Any, subscribed: anyio.Event, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set *subscribed* once the route subscribes, via both spellings (#3972 style)."""
    real_subscribe = mod._bus.subscribe

    def _subscribe() -> queue.SimpleQueue[dict[str, Any]]:
        q = real_subscribe()
        subscribed.set()
        return q

    monkeypatch.setattr(mod, "subscribe", _subscribe)
    monkeypatch.setattr(mod._bus, "subscribe", _subscribe)


async def _discard(_message: dict[str, Any]) -> None:
    return None


class TestSessionEndsOnDeparture:
    @pytest.mark.parametrize("channel", _CHANNELS)
    def test_departed_client_ends_handler_without_any_event(
        self, channel: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _sse_app(channel, monkeypatch)
        mod = _MODULES[channel]
        subscribed = anyio.Event()
        _instrument_subscribe(mod, subscribed, monkeypatch)

        async def _receive() -> dict[str, Any]:
            await subscribed.wait()
            return {"type": "http.disconnect"}

        async def _run() -> None:
            with anyio.fail_after(5):
                await app(_scope(f"/{channel}"), _receive, _discard)

        anyio.run(_run)
        assert len(mod._subscribers) == 0


class TestSessionEndsOnExitSignal:
    @pytest.mark.parametrize("channel", _CHANNELS)
    def test_exit_signal_ends_handler_with_connected_client(
        self, channel: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app = _sse_app(channel, monkeypatch)
        mod = _MODULES[channel]
        subscribed = anyio.Event()
        _instrument_subscribe(mod, subscribed, monkeypatch)

        async def _receive() -> dict[str, Any]:
            await anyio.sleep_forever()
            raise AssertionError  # unreachable

        async def _run() -> None:
            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(app, _scope(f"/{channel}"), _receive, _discard)
                    await subscribed.wait()
                    AppStatus.should_exit = True

        anyio.run(_run)
        assert len(mod._subscribers) == 0


class TestOperatorConnectionEndsSession:
    """The cw-operator route with ``?connection_id=`` (#3979) ends the same way.

    The per-connection registry entry is created when the stream opens and must
    be removed when the session ends, both on departure and on an exit signal.
    """

    _CONNECTION_ID = "conn-4030abcd"

    def _app(self, registry: SubscriptionRegistry) -> Any:
        routes = list(_operator_mod.build_operator_routes(registry))
        for route in routes:
            if isinstance(route, Mount) and route.path == "/sse/operator":
                return route.app
        message = "no Mount at /sse/operator"
        raise AssertionError(message)

    def _connection_scope(self) -> dict[str, Any]:
        scope = _scope("/operator")
        scope["query_string"] = f"connection_id={self._CONNECTION_ID}".encode()
        return scope

    def test_departed_connection_is_released(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry = SubscriptionRegistry()
        app = self._app(registry)
        mod = _operator_mod
        subscribed = anyio.Event()
        _instrument_subscribe(mod, subscribed, monkeypatch)

        async def _receive() -> dict[str, Any]:
            await subscribed.wait()
            return {"type": "http.disconnect"}

        async def _run() -> None:
            with anyio.fail_after(5):
                await app(self._connection_scope(), _receive, _discard)

        anyio.run(_run)
        assert len(mod._subscribers) == 0
        assert registry.get(self._CONNECTION_ID) is None

    def test_exit_signal_releases_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registry = SubscriptionRegistry()
        app = self._app(registry)
        mod = _operator_mod
        subscribed = anyio.Event()
        _instrument_subscribe(mod, subscribed, monkeypatch)

        async def _receive() -> dict[str, Any]:
            await anyio.sleep_forever()
            raise AssertionError  # unreachable

        async def _run() -> None:
            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(app, self._connection_scope(), _receive, _discard)
                    await subscribed.wait()
                    AppStatus.should_exit = True

        anyio.run(_run)
        assert len(mod._subscribers) == 0
        assert registry.get(self._CONNECTION_ID) is None
