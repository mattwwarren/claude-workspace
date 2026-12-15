"""Channel proxy lifecycle: stdin EOF, reconnect, item guard (#3970, #3975).

Each test runs ``run_proxy`` against a fake stdio client (``run_with_client``)
and a scripted or real upstream. Delays are patched or recorded so the suite
never waits on a real backoff. ``run_with_client`` bounds every run, so a proxy
that fails to exit fails the test with ``TimeoutError`` instead of hanging.
"""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

starlette = pytest.importorskip(
    "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
)

from cw import _events_channel_base as base
from cw._events_channel_base import (
    ChannelProxyConfig,
    relay_upstream,
    run_proxy,
)
from tests._shared.channel_proxy import (
    Connect,
    Fail,
    Hang,
    LocalSseServer,
    ProxyClient,
    _make_channel_session_message,
    _make_test_config,
    record_sleeps,
    run_with_client,
    scripted_sse,
)
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.platform_sensitive

_EVENT_TYPE = "events-base-test-event"
_SRC_ROOT = _REPO_ROOT / "src"
_CLIENT = "acme"


def _event(name: str, client: str = _CLIENT) -> Any:
    return _make_channel_session_message(_EVENT_TYPE, {"event": name, "client": client})


def _assert_every_url_is_query_free(
    config: ChannelProxyConfig, urls: list[str]
) -> None:
    """Every dialled URL is exactly base + sse_path: no client id, no query (#3972)."""
    live_url = f"{config.default_base_url}{config.sse_path}"
    assert urls
    assert urls == [live_url] * len(urls)


def _config(**overrides: Any) -> ChannelProxyConfig:
    return _make_test_config(**overrides)


async def _wait_until(predicate: Callable[[], bool]) -> None:
    """Poll without sleeping, so a recorded ``anyio.sleep`` is not disturbed."""
    import anyio

    with anyio.fail_after(10):
        while not predicate():
            await anyio.lowlevel.checkpoint()


async def _read_link_pair(client: ProxyClient) -> tuple[Any, Any]:
    """The error-level log push and the channel push of one link notice."""
    log_msg = await client.next_message()
    channel_msg = await client.next_message()
    return log_msg, channel_msg


def _link_event(log_msg: Any) -> str:
    return str(log_msg.params["data"]["event"])


def _patch_delays(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(base, "_RECONNECT_INITIAL_SECONDS", seconds)
    monkeypatch.setattr(base, "_RECONNECT_CAP_SECONDS", seconds)


# ---------------------------------------------------------------------------
# The harness itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("opens_stdio", [True, False], ids=["opened", "never-opened"])
def test_run_with_client_fails_when_proxy_exits_early(
    monkeypatch: pytest.MonkeyPatch, opens_stdio: bool
) -> None:
    import anyio
    import mcp.server.stdio as stdio_mod

    async def _main() -> None:
        if opens_stdio:
            async with stdio_mod.stdio_server():
                pass

    async def _never_finishes(_client: ProxyClient) -> None:
        await anyio.sleep_forever()

    with pytest.raises(AssertionError, match="exited before the client script"):
        run_with_client(monkeypatch, lambda: anyio.run(_main), _never_finishes)


# ---------------------------------------------------------------------------
# #3970: exit when stdin closes
# ---------------------------------------------------------------------------


def test_stdin_eof_exits_while_upstream_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    send, read = anyio.create_memory_object_stream[Any](1)
    script = scripted_sse(monkeypatch, [Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(script.urls))
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(_CLIENT, config=config),
        _client_script,
    )
    send.close()
    read.close()


def test_stdin_eof_during_backoff_sleep_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_RECONNECT_INITIAL_SECONDS", 3600)
    monkeypatch.setattr(base, "_RECONNECT_CAP_SECONDS", 3600)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        assert _link_event(await client.next_message()) == "upstream_disconnected"
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_stdin_eof_during_connect_attempt_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_CONNECT_TIMEOUT_SECONDS", 3600)
    script = scripted_sse(monkeypatch, [Hang()])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(script.urls))
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_relay_returns_false_when_stdio_closed() -> None:
    import anyio

    config = _config()

    async def _run() -> bool:
        up_send, up_read = anyio.create_memory_object_stream[Any](1)
        out_send, out_read = anyio.create_memory_object_stream[Any](1)
        with up_read, out_send:
            await out_read.aclose()
            await up_send.send(_event("probe.a"))
            await up_send.aclose()
            return await relay_upstream(up_read, out_send, _CLIENT, config=config)

    assert anyio.run(_run) is False


@pytest.mark.integration
@pytest.mark.parametrize(
    "server_up", [True, False], ids=["server-open", "server-not-up"]
)
def test_real_stdio_proxy_exits_on_stdin_eof(
    monkeypatch: pytest.MonkeyPatch, server_up: bool, tmp_path: Path
) -> None:
    """The real stdin reader thread: the process exits when stdin closes."""
    monkeypatch.delenv("CW_QUEUE_EVENTS_BASE_URL", raising=False)
    server = LocalSseServer()
    if server_up:
        server.start()
        base_url = server.base_url
    else:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        base_url = f"http://127.0.0.1:{probe.getsockname()[1]}"
        probe.close()
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "PYTHONPATH": str(_SRC_ROOT),
        "NO_PROXY": "127.0.0.1",
        "CW_QUEUE_EVENTS_BASE_URL": base_url,
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "cw",
            "queue-channel",
            "proxy",
            "--client-id",
            _CLIENT,
        ],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        if server_up:
            deadline = time.monotonic() + 20
            while server.connections == 0 and time.monotonic() < deadline:
                time.sleep(0.05)
            assert server.connections >= 1, "proxy never connected to the server"
        _out, err = proc.communicate(input=b"", timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
        server.stop()
    assert proc.returncode == 0
    if server_up:
        assert b"Traceback" not in err


# ---------------------------------------------------------------------------
# #3975: reconnect with backoff
# ---------------------------------------------------------------------------


def test_upstream_goes_away_and_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real sse_client against a server that stops, misses an event, and returns."""
    server = LocalSseServer()
    server.start()
    config = _config()
    monkeypatch.setenv(config.base_url_env, server.base_url)
    monkeypatch.delenv(config.client_id_env, raising=False)
    _patch_delays(monkeypatch, 0)

    def _publish(name: str, offset: int) -> None:
        server.publish(
            {"event": name, "client": _CLIENT},
            notification_type=_EVENT_TYPE,
            offset=offset,
        )

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: server.connections >= 1)
        _publish("probe.a", 0)
        first = await client.next_message()
        assert "probe.a" in first.params["content"]
        server.stop()
        loss_log, loss_channel = await _read_link_pair(client)
        assert _link_event(loss_log) == "upstream_disconnected"
        assert loss_log.params["level"] == "error"
        assert loss_channel.params["meta"]["event_type"] == "upstream_disconnected"
        _publish("probe.gap", 1)
        server.start()
        recover_log, recover_channel = await _read_link_pair(client)
        assert _link_event(recover_log) == "upstream_reconnected"
        assert recover_channel.params["meta"]["event_type"] == "upstream_reconnected"
        _publish("probe.live", 2)
        # Neither the delivered event nor the gap event comes first.
        pushed = await client.next_message()
        assert "probe.live" in pushed.params["content"]
        assert client.drain_nowait() == []
        await client.close_stdin()

    try:
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    finally:
        server.stop()


def test_bad_item_then_good_item(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A bad item is logged once and skipped; the link stays up."""
    import anyio

    def _meta(data: dict[str, Any]) -> dict[str, str]:
        if data.get("event") == "bad":
            msg = "poisoned payload"
            raise ValueError(msg)
        return {"event_type": str(data.get("event", ""))}

    config = _config(build_meta=_meta)
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    send, read = anyio.create_memory_object_stream[Any](10)
    script = scripted_sse(monkeypatch, [Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        # Items flow only after the handshake: a pre-loaded item could race the
        # initialize reply (real SSE connect latency hides that ordering).
        await client.handshake()
        send.send_nowait(_event("bad"))
        send.send_nowait(_event("good"))
        pushed = await client.next_message()
        assert "good" in pushed.params["content"]
        assert len(script.urls) == 1
        await client.close_stdin()

    with caplog.at_level(logging.ERROR, logger="cw._events_channel_base"):
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    send.close()
    read.close()
    skips = [r for r in caplog.records if "skipping an upstream item" in r.getMessage()]
    assert len(skips) == 1
    assert skips[0].exc_info is not None


def test_non_dict_data_item_is_skipped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import anyio
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCNotification

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    send, read = anyio.create_memory_object_stream[Any](10)
    junk = SessionMessage(
        message=JSONRPCNotification(
            jsonrpc="2.0",
            method="notifications/message",
            params={"level": "info", "logger": "x", "data": "not-a-dict"},
        )
    )
    scripted_sse(monkeypatch, [Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        send.send_nowait(junk)
        send.send_nowait(_event("good"))
        pushed = await client.next_message()
        assert "good" in pushed.params["content"]
        await client.close_stdin()

    with caplog.at_level(logging.ERROR, logger="cw._events_channel_base"):
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    send.close()
    read.close()
    skips = [r for r in caplog.records if "skipping an upstream item" in r.getMessage()]
    assert len(skips) == 1


def test_backoff_doubles_to_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        loss_log, loss_channel = await _read_link_pair(client)
        assert loss_log.method == "notifications/message"
        assert _link_event(loss_log) == "upstream_disconnected"
        assert loss_channel.method == "notifications/claude/channel"
        assert loss_channel.params["meta"]["event_type"] == "upstream_disconnected"
        await _wait_until(lambda: len(delays) >= 7)
        assert delays[:7] == [1, 2, 4, 8, 16, 30, 30]
        # A notice is sent before its attempt's backoff sleep, so any repeat
        # from these seven attempts is already buffered.
        assert client.drain_nowait() == []
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_short_lived_connections_keep_backing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    closed_send, closed_read = anyio.create_memory_object_stream[Any](1)
    closed_send.close()
    scripted_sse(monkeypatch, [Connect(closed_read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(delays) >= 4)
        assert delays[:4] == [1, 2, 4, 8]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    closed_read.close()


def test_healthy_connection_resets_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_RECONNECT_HEALTHY_SECONDS", 0.0)
    delays = record_sleeps(monkeypatch)
    closed_send, closed_read = anyio.create_memory_object_stream[Any](1)
    closed_send.close()
    scripted_sse(monkeypatch, [Connect(closed_read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(delays) >= 4)
        assert delays[:4] == [1, 1, 1, 1]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    closed_read.close()


def test_server_not_up_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    send, read = anyio.create_memory_object_stream[Any](10)
    script = scripted_sse(
        monkeypatch,
        [Fail(ConnectionError("down")), Fail(ConnectionError("down")), Connect(read)],
    )

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        send.send_nowait(_event("probe.late"))
        assert _link_event(await client.next_message()) == "upstream_disconnected"
        await client.next_message()
        assert _link_event(await client.next_message()) == "upstream_reconnected"
        await client.next_message()
        pushed = await client.next_message()
        assert "probe.late" in pushed.params["content"]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    assert delays[:2] == [1, 2]
    assert len(script.urls) == 3
    _assert_every_url_is_query_free(config, script.urls)
    send.close()
    read.close()


@pytest.mark.parametrize(
    ("client_id", "expected_client"),
    [
        pytest.param(_CLIENT, _CLIENT, id="scoped"),
        pytest.param(None, None, id="unscoped"),
    ],
)
def test_notice_client_is_filter_client(
    monkeypatch: pytest.MonkeyPatch, client_id: str | None, expected_client: str | None
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        log_msg, channel_msg = await _read_link_pair(client)
        data = log_msg.params["data"]
        assert data["client"] == expected_client
        assert socket.gethostname() not in json.dumps(data)
        assert socket.gethostname() not in json.dumps(channel_msg.params)
        meta = channel_msg.params["meta"]
        if expected_client is None:
            assert "client" not in meta
        else:
            assert meta["client"] == expected_client
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(client_id, config=config),
        _client_script,
    )


def test_no_notice_before_initialized(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    script = scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])

    async def _client_script(client: ProxyClient) -> None:
        import anyio

        await client.initialize()
        await _wait_until(lambda: len(script.urls) >= 1)
        # The first failed attempt holds the loss notice until initialized: the
        # supervisor waits on client_ready, so nothing is written meanwhile.
        await anyio.sleep(0.05)
        assert client.drain_nowait() == []
        await client.initialized()
        assert _link_event(await client.next_message()) == "upstream_disconnected"
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_first_connect_success_sends_no_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    send, read = anyio.create_memory_object_stream[Any](10)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        send.send_nowait(_event("probe.first"))
        first = await client.next_message()
        assert "probe.first" in first.params["content"]
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    send.close()
    read.close()


def test_connect_timeout_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    monkeypatch.setattr(base, "_CONNECT_TIMEOUT_SECONDS", 0.05)
    _patch_delays(monkeypatch, 0)
    import anyio

    send, read = anyio.create_memory_object_stream[Any](1)
    script = scripted_sse(monkeypatch, [Hang(), Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(script.urls) >= 2)
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    send.close()
    read.close()


def test_exception_group_failure_is_retried_and_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    memory_stream: Callable[[int], tuple[Any, Any]],
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    delays = record_sleeps(monkeypatch)
    group = ExceptionGroup("g", [ConnectionError("boom")])
    _send, read = memory_stream(1)
    script = scripted_sse(monkeypatch, [Fail(group), Fail(group), Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(script.urls) >= 3)
        await client.close_stdin()

    with caplog.at_level(logging.DEBUG, logger="cw._events_channel_base"):
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("ConnectionError: boom" in w for w in warnings)
    outages = [
        r
        for r in caplog.records
        if r.levelno == logging.ERROR and r.exc_info is not None
    ]
    assert len(outages) == 1
    assert delays[:2] == [1, 2]


class _Interrupt(BaseException):
    """Stands in for KeyboardInterrupt/SystemExit, which pytest treats specially."""


def test_base_exception_group_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    record_sleeps(monkeypatch)
    group = BaseExceptionGroup("g", [_Interrupt()])
    script = scripted_sse(monkeypatch, [Fail(group), Hang()])

    async def _client_script(client: ProxyClient) -> None:
        import anyio

        await client.handshake()
        await anyio.sleep_forever()

    with pytest.raises(BaseExceptionGroup) as excinfo:
        run_with_client(
            monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
        )
    assert excinfo.group_contains(_Interrupt)
    assert len(script.urls) == 1


def test_every_attempt_url_is_query_free(monkeypatch: pytest.MonkeyPatch) -> None:
    """No attempt, first or later, sends a client_id, even after a success."""
    import anyio

    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    record_sleeps(monkeypatch)
    closed_send, closed_read = anyio.create_memory_object_stream[Any](1)
    closed_send.close()
    first_read = closed_read.clone()
    script = scripted_sse(
        monkeypatch,
        [
            Connect(first_read),
            Fail(ConnectionError("down")),
            Connect(closed_read),
        ],
    )

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: len(script.urls) >= 4)
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    first_read.close()
    closed_read.close()
    _assert_every_url_is_query_free(config, script.urls)


def test_recovery_message_says_gap_events_were_not_sent(
    monkeypatch: pytest.MonkeyPatch,
    memory_stream: Callable[[int], tuple[Any, Any]],
) -> None:
    config = _config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    record_sleeps(monkeypatch)
    _send, read = memory_stream(1)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down")), Connect(read)])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _read_link_pair(client)
        recover_log, _ = await _read_link_pair(client)
        assert recover_log.params["data"]["message"] == (
            f"{config.server_name}: connected to the channel server. Events from "
            "the gap are not replayed and may not have been sent; read current state "
            "at its source."
        )
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )


def test_block_all_never_connects_and_notifies_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(filter_by_repo=True, resolve_repo=lambda _client: None)
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    script = scripted_sse(monkeypatch, [Hang()])

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        failure = await client.next_message()
        assert failure.params["data"]["event"] == "repo_resolution_failed"
        assert client.drain_nowait() == []
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: run_proxy(_CLIENT, config=config), _client_script
    )
    assert script.urls == []


def test_block_all_relay_returns_false_when_stdio_closed() -> None:
    import anyio

    config = _config()

    async def _run() -> bool:
        up_send, up_read = anyio.create_memory_object_stream[Any](1)
        out_send, out_read = anyio.create_memory_object_stream[Any](1)
        await out_read.aclose()
        up_send.close()
        with up_read, out_send:
            return await relay_upstream(
                up_read, out_send, _CLIENT, config=config, block_all=True
            )

    assert anyio.run(_run) is False


# ---------------------------------------------------------------------------
# ProxyExtension hooks (#3979)
# ---------------------------------------------------------------------------


def _ext_config() -> ChannelProxyConfig:
    """Like the operator CONFIG: the server filters, so the proxy does not."""
    return _config(filter_by_client=False)


class _FakeExtension:
    """A recording :class:`~cw._events_channel_base.ProxyExtension`."""

    def __init__(
        self,
        *,
        client: str | None = "ext-client",
        note: str | None = "ext note.",
        open_gate: bool = True,
    ) -> None:
        self.log: list[str] = []
        self.client = client
        self.note = note
        self.open_gate = open_gate

    def sse_query(self) -> str:
        return "?connection_id=abc"

    def server_handlers(self) -> dict[str, Any]:
        return {}

    def scope_client(self) -> str | None:
        return self.client

    def scope_sentence(self) -> str:
        return "Scope: from the extension."

    def reconnect_note(self) -> str | None:
        return self.note

    def relays(self) -> bool:
        return self.open_gate

    async def connected(self, notify: Any) -> bool:
        self.log.append("connected")
        ok: bool = await notify({"event": "ext_notice", "client": None}, "warning")
        return ok


def test_extension_registers_after_initialized_and_before_relay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    config = _ext_config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    send, read = anyio.create_memory_object_stream[Any](10)
    script = scripted_sse(monkeypatch, [Connect(read)])
    extension = _FakeExtension()

    async def _client_script(client: ProxyClient) -> None:
        await client.initialize()
        await _wait_until(lambda: bool(script.urls))
        assert extension.log == []
        await client.initialized()
        notice_log = await client.next_message()
        assert notice_log.params["level"] == "warning"
        assert notice_log.params["data"]["event"] == "ext_notice"
        notice_channel = await client.next_message()
        assert notice_channel.params["meta"] == {"event_type": "ext_notice"}
        send.send_nowait(_event("after.register"))
        pushed = await client.next_message()
        assert "after.register" in pushed.params["content"]
        assert extension.log == ["connected"]
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(None, config=config, extension=extension),
        _client_script,
    )
    send.close()
    read.close()
    assert script.urls == [
        f"{config.default_base_url}{config.sse_path}?connection_id=abc"
    ]


def test_extension_registers_before_the_reconnect_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    config = _ext_config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    first_send, first_read = anyio.create_memory_object_stream[Any](10)
    first_send.close()  # the first connection ends at once
    _second_send, second_read = anyio.create_memory_object_stream[Any](10)
    scripted_sse(monkeypatch, [Connect(first_read), Connect(second_read)])
    extension = _FakeExtension()

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        events: list[str] = []
        while "upstream_reconnected" not in events:
            message = await client.next_message()
            if message.method != "notifications/message":
                continue
            data = message.params["data"]
            events.append(str(data["event"]))
            if data["event"] == "upstream_reconnected":
                assert data["message"].endswith(" ext note.")
                assert "not replayed" in data["message"]
                assert data["client"] == "ext-client"
        # Registration on the second connect precedes the reconnect notice.
        assert events == [
            "ext_notice",
            "upstream_disconnected",
            "ext_notice",
            "upstream_reconnected",
        ]
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(None, config=config, extension=extension),
        _client_script,
    )
    first_read.close()
    _second_send.close()
    second_read.close()


def test_reconnect_note_none_sends_no_reconnect_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    config = _ext_config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    first_send, first_read = anyio.create_memory_object_stream[Any](10)
    first_send.close()
    second_send, second_read = anyio.create_memory_object_stream[Any](10)
    scripted_sse(monkeypatch, [Connect(first_read), Connect(second_read)])
    extension = _FakeExtension(note=None)

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: extension.log == ["connected", "connected"])
        second_send.send_nowait(_event("live"))
        events: list[str] = []
        while True:
            message = await client.next_message()
            if message.method == "notifications/message":
                events.append(str(message.params["data"]["event"]))
            elif "live" in message.params["content"]:
                break
        assert "upstream_reconnected" not in events
        assert "upstream_disconnected" in events
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(None, config=config, extension=extension),
        _client_script,
    )
    second_send.close()
    first_read.close()
    second_read.close()


def test_shut_extension_gate_forwards_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import anyio

    config = _ext_config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    send, read = anyio.create_memory_object_stream[Any](10)
    scripted_sse(monkeypatch, [Connect(read)])
    extension = _FakeExtension(open_gate=False)

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        await client.next_message()  # ext_notice log push
        await client.next_message()  # ext_notice channel push
        send.send_nowait(_event("blocked"))
        await _wait_until(lambda: send.statistics().current_buffer_used == 0)
        for _ in range(20):
            await anyio.lowlevel.checkpoint()
        assert client.drain_nowait() == []
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(None, config=config, extension=extension),
        _client_script,
    )
    send.close()
    read.close()


def test_link_notice_client_comes_from_the_extension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _ext_config()
    monkeypatch.delenv(config.client_id_env, raising=False)
    monkeypatch.delenv(config.base_url_env, raising=False)
    _patch_delays(monkeypatch, 0)
    scripted_sse(monkeypatch, [Fail(ConnectionError("down"))])
    extension = _FakeExtension(client="inferred")

    async def _client_script(client: ProxyClient) -> None:
        await client.handshake()
        log_msg, channel_msg = await _read_link_pair(client)
        assert log_msg.params["data"]["client"] == "inferred"
        assert channel_msg.params["meta"]["client"] == "inferred"
        await client.close_stdin()

    run_with_client(
        monkeypatch,
        lambda: run_proxy(None, config=config, extension=extension),
        _client_script,
    )
