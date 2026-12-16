"""Tests for cw._sse_util: guarded SSE send helper and the shared SSE session body."""

from __future__ import annotations

import queue
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

anyio = pytest.importorskip(
    "anyio", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from cw._sse_util import _drain_to_peer, _send_or_close, serve_sse_session


class TestSendOrClose:
    def test_success_path(self) -> None:
        async def _run() -> tuple[bool, str]:
            send, recv = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            with send, recv:
                ok = await _send_or_close(send, "hello")
                received = await recv.receive()
                return ok, received

        ok, received = anyio.run(_run)
        assert ok is True
        assert received == "hello"

    def test_closed_resource_error_path(self) -> None:
        async def _run() -> bool:
            send, recv = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            with recv:
                await send.aclose()
                return await _send_or_close(send, "hello")

        assert anyio.run(_run) is False

    def test_broken_resource_error_path(self) -> None:
        async def _run() -> bool:
            send, recv = anyio.create_memory_object_stream[Any](max_buffer_size=5)
            with send:
                await recv.aclose()
                return await _send_or_close(send, "hello")

        assert anyio.run(_run) is False


_INIT_OPTIONS = object()


class _FakeSse:
    """Stands in for ``SseServerTransport``: yields the server-side stream pair.

    ``read_send`` is the peer's side of the read stream (closing it models the
    peer departing); ``write_recv`` is what the peer reads back.
    """

    def __init__(
        self,
        make_stream: Callable[[int], tuple[Any, Any]],
        *,
        connect_error: Exception | None = None,
    ) -> None:
        self.read_send, self.read_recv = make_stream(0)
        self.write_send, self.write_recv = make_stream(8)
        self._connect_error = connect_error

    @asynccontextmanager
    async def connect_sse(
        self, scope: Any, receive: Any, send: Any
    ) -> AsyncGenerator[tuple[Any, Any]]:
        if self._connect_error is not None:
            raise self._connect_error
        yield (self.read_recv, self.write_send)


class _FakeMcpServer:
    """Stands in for ``mcp.server.Server``: drains reads until the peer closes."""

    name = "t"

    def __init__(self, *, run_error: Exception | None = None) -> None:
        self._run_error = run_error

    def create_initialization_options(self) -> object:
        return _INIT_OPTIONS

    async def run(self, read_stream: Any, write_stream: Any, options: Any) -> None:
        if self._run_error is not None:
            raise self._run_error
        async for _ in read_stream:
            pass


class TestServeSseSession:
    def test_returns_when_peer_departs_with_no_event(
        self, memory_stream: Callable[[int], tuple[Any, Any]]
    ) -> None:
        async def _run() -> tuple[list[Any], queue.SimpleQueue[dict[str, Any]]]:
            sse = _FakeSse(memory_stream)
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            closed: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    open_queue=open_queue,
                    close_queue=closed.append,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    await sse.read_send.aclose()
            return closed, q

        closed, q = anyio.run(_run)
        assert len(closed) == 1
        assert closed[0] is q

    def test_delivers_queued_event_then_ends(
        self, memory_stream: Callable[[int], tuple[Any, Any]]
    ) -> None:
        pytest.importorskip("mcp", reason="requires mcp extras")

        async def _run() -> tuple[Any, list[Any], list[Any]]:
            sse = _FakeSse(memory_stream)
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            q.put({"k": "v"})
            closed: list[Any] = []
            received: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    open_queue=open_queue,
                    close_queue=closed.append,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    received.append(await sse.write_recv.receive())
                    await sse.read_send.aclose()
            return received[0], received, closed

        msg, _received, closed = anyio.run(_run)
        notification = msg.message
        assert notification.method == "notifications/message"
        assert notification.params["logger"] == "t"
        assert notification.params["data"] == {"k": "v"}
        assert len(closed) == 1

    def test_ends_when_write_peer_is_gone(
        self, memory_stream: Callable[[int], tuple[Any, Any]]
    ) -> None:
        pytest.importorskip("mcp", reason="requires mcp extras")

        async def _run() -> list[Any]:
            sse = _FakeSse(memory_stream)
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            closed: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    open_queue=open_queue,
                    close_queue=closed.append,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    await sse.write_recv.aclose()
                    q.put({"k": 1})
            return closed

        assert len(anyio.run(_run)) == 1

    def test_unsubscribes_when_session_raises(
        self, memory_stream: Callable[[int], tuple[Any, Any]]
    ) -> None:
        q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
        closed: list[Any] = []

        async def _run() -> None:
            with anyio.fail_after(5):
                await serve_sse_session(
                    _FakeSse(memory_stream),
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(run_error=RuntimeError("boom")),
                    open_queue=lambda: q,
                    close_queue=closed.append,
                )

        with pytest.raises(BaseExceptionGroup):
            anyio.run(_run)
        assert closed == [q]

    def test_connect_failure_never_subscribes(
        self, memory_stream: Callable[[int], tuple[Any, Any]]
    ) -> None:
        opened: list[Any] = []
        closed: list[Any] = []

        def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
            opened.append(True)
            return queue.SimpleQueue()

        async def _run() -> None:
            with anyio.fail_after(5):
                await serve_sse_session(
                    _FakeSse(memory_stream, connect_error=ValueError("no connect")),
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    open_queue=open_queue,
                    close_queue=closed.append,
                )

        with pytest.raises(ValueError, match="no connect"):
            anyio.run(_run)
        assert opened == []
        assert closed == []


class TestDrainToPeer:
    def test_sleeps_while_empty_then_sends_then_exits_on_closed_peer(self) -> None:
        pytest.importorskip("mcp", reason="requires mcp extras")

        async def _run() -> Any:
            send, recv = anyio.create_memory_object_stream[Any](8)
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            with send, recv, anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_drain_to_peer, q, send, "t")
                    await anyio.sleep(0)
                    q.put({"n": 1})
                    first = await recv.receive()
                    await recv.aclose()
                    q.put({"n": 2})
                    # The drain's next send hits a closed peer and it returns,
                    # ending the group.
            return first

        first = anyio.run(_run)
        assert first.message.params["data"] == {"n": 1}


class TestNextRecordHook:
    """A route's ``next_record`` hook replaces the default queue read (#3979)."""

    def test_hook_records_are_sent_and_hook_none_skips(
        self, memory_stream: Callable[[int], tuple[Any, Any]]
    ) -> None:
        pytest.importorskip("mcp", reason="requires mcp extras")

        async def _run() -> tuple[Any, list[Any]]:
            sse = _FakeSse(memory_stream)
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            closed: list[Any] = []
            pending: list[dict[str, Any] | None] = [None, {"shaped": 1}]

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def next_record(
                _q: queue.SimpleQueue[dict[str, Any]],
            ) -> dict[str, Any] | None:
                if not pending:
                    await anyio.sleep(0.01)
                    return None
                return pending.pop(0)

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    open_queue=open_queue,
                    close_queue=closed.append,
                    next_record=next_record,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    msg = await sse.write_recv.receive()
                    await sse.read_send.aclose()
            return msg, closed

        msg, closed = anyio.run(_run)
        assert msg.message.params["data"] == {"shaped": 1}
        assert len(closed) == 1

    def test_closed_peer_under_hook_ends_session(
        self, memory_stream: Callable[[int], tuple[Any, Any]]
    ) -> None:
        pytest.importorskip("mcp", reason="requires mcp extras")

        async def _run() -> list[Any]:
            sse = _FakeSse(memory_stream)
            subscribed = anyio.Event()
            q: queue.SimpleQueue[dict[str, Any]] = queue.SimpleQueue()
            closed: list[Any] = []

            def open_queue() -> queue.SimpleQueue[dict[str, Any]]:
                subscribed.set()
                return q

            async def next_record(
                _q: queue.SimpleQueue[dict[str, Any]],
            ) -> dict[str, Any] | None:
                await anyio.sleep(0.01)
                return {"tick": 1}

            async def _session() -> None:
                await serve_sse_session(
                    sse,
                    {},
                    None,
                    None,
                    mcp_server=_FakeMcpServer(),
                    open_queue=open_queue,
                    close_queue=closed.append,
                    next_record=next_record,
                )

            with anyio.fail_after(5):
                async with anyio.create_task_group() as tg:
                    tg.start_soon(_session)
                    await subscribed.wait()
                    await sse.write_recv.aclose()
            return closed

        closed = anyio.run(_run)
        assert len(closed) == 1
