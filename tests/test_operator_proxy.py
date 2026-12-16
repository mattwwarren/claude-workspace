"""cw-operator proxy: initial scope, registration, tools and the live path (#3979).

Two kinds of run, and no third. A fake registry client (``FakeRegistryClient``)
with a scripted SSE upstream drives every registration and tool case without a
server. The live cases run the real proxy and the real ``RegistryClient``
against the real routes on an ephemeral uvicorn server, whose URL is set in
``CW_OPERATOR_EVENTS_BASE_URL``. An autouse fixture points that variable at a
dummy loopback URL for every other test, so no proxy here can reach the default
``127.0.0.1:8789``, where a live channel server may be running.

The expected texts are copied from the plan, not imported from the module under
test, so a reworded notice or tool description fails here.
"""

from __future__ import annotations

import itertools
import json
import logging
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

pytest.importorskip("starlette", reason="requires mcp extras: pip install 'cw[mcp]'")
pytest.importorskip("mcp", reason="requires mcp extras: pip install 'cw[mcp]'")

import cw.config
import cw.cw_operator_events as operator_events
from cw import _events_channel_base as base
from cw.cw_operator_events import _NOTIFICATION_TYPE, broadcast, build_operator_routes
from cw.cw_operator_events_channel import BASE_URL_ENV, CONFIG
from cw.models.subscription import MarkRequest, SubscriptionRequest, short_id
from cw.operator_client import (
    BAD_REPLY,
    SERVER_UNREACHABLE,
    SERVER_UNSUPPORTED,
    RegistryClient,
    RegistryError,
)
from cw.operator_proxy import (
    CLIENT_ID_ENV,
    SOURCE_CWD,
    SOURCE_FLAG,
    resolve_initial_scope,
)
from cw.operator_proxy import run_proxy as run_operator_proxy
from cw.operator_subscription_routes import build_subscription_routes
from cw.subscription_registry import SubscriptionRegistry
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._shared.channel_proxy import (
    Connect,
    Hang,
    LiveAsgiServer,
    ProxyClient,
    _make_channel_session_message,
    capture_sse_url,
    run_with_client,
    scripted_sse,
)
from tests._shared.operator_registry import FakeRegistryClient

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

pytestmark = pytest.mark.platform_sensitive

_ACME = "acme"
_GLOBEX = "globex"
_DUMMY_URL = "http://127.0.0.1:9"
_LOG_METHOD = "notifications/message"
_CHANNEL_METHOD = "notifications/claude/channel"
_LOGGER_NAME = "cw.operator_proxy"
_STREAM_BUFFER = 10
_FAILURES_BEFORE_PARK = 3
_PARK_DEADLINE_SECONDS = 30.0
_POLL_ATTEMPTS = 1000
_POLL_SECONDS = 0.005
_REQUEST_IDS = itertools.count(10)

_EMPTY_REASON_TEMPLATE = (
    "cw-operator: this session is subscribed to nothing, so no operator events "
    "are forwarded. Reason: {reason}. Call subscribe(client, lanes?, tickets?) "
    "to choose a scope."
)
_WORKER_REASON = "this is a dispatched worker session, which does not subscribe"
_CLIENT_NOTE = (
    "The subscription was sent again. Marks from before the reconnect were "
    "dropped; mark again."
)
_EMPTY_NOTE = (
    "This session is subscribed to nothing. Marks from before the reconnect "
    "were dropped; mark again."
)
_UNKNOWN_CLIENT_DETAIL = "no configured cw client 'acme'"

# Verbatim from the plan's "Tools" section.
_DESCRIPTIONS = {
    "subscribe": (
        "Replace this session's subscription on the cw-operator channel. `client` "
        "is a configured cw client. `lanes` and `tickets` narrow it; with neither, "
        "the whole client. The new scope replaces the old one (it does not add to "
        "it). An unknown client or lane is refused and the previous scope stays. "
        "Returns the subscription the server now holds. Changes no dev-queue row."
    ),
    "status": (
        "Show this session's subscription; the rows in its scope that are parked "
        "(including held ones) or stuck right now, each with its next cw command "
        "when there is one; and other sessions whose scope or marks overlap yours. "
        "Read-only; changes no dev-queue row. Can take several seconds on a large "
        "queue. An error result means the state is unknown, not that nothing is "
        "parked."
    ),
    "mark": (
        "Tell other sessions you are working on a ticket or a PR. Pass exactly one "
        "of `ticket` (an id, with or without a leading #) or `pr` (a PR number in "
        "your subscribed client). Advisory only: it blocks nothing, approves "
        "nothing and changes no dev-queue row. Other sessions see it in their "
        "`status` and on pushes about that ticket or PR. Marks are dropped when "
        "this session's connection drops. Returns your marks."
    ),
    "unmark": (
        "Remove your own mark from a ticket or a PR. Pass exactly one of `ticket` "
        "or `pr`. Removing a mark you do not hold is not an error. It cannot "
        "remove another session's mark. Returns your marks."
    ),
}


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _operator_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No env client, a dummy base URL, and no waiting on the reconnect backoff."""
    monkeypatch.delenv(CLIENT_ID_ENV, raising=False)
    monkeypatch.setenv(BASE_URL_ENV, _DUMMY_URL)
    monkeypatch.setattr(base, "_RECONNECT_INITIAL_SECONDS", 0)
    monkeypatch.setattr(base, "_RECONNECT_CAP_SECONDS", 0)


@pytest.fixture(autouse=True)
def _reset_operator_channel() -> Iterator[None]:
    """Clear the operator channel's in-process subscribers and offset counter."""

    def _reset() -> None:
        with operator_events._lock:
            operator_events._subscribers.clear()
        with operator_events._file_lock:
            operator_events._event_offset[0] = 0

    _reset()
    yield
    _reset()


@dataclass
class _ProbedFake(FakeRegistryClient):
    """Records ``probe()`` at every PUT, to see what the proxy had done by then."""

    probe: Callable[[], int] | None = None
    probed: list[int] = field(default_factory=list)

    def put_scope(self, request: SubscriptionRequest) -> Any:
        if self.probe is not None:
            self.probed.append(self.probe())
        return super().put_scope(request)


@dataclass
class _CrashingFake(FakeRegistryClient):
    """``status`` fails with an error whose text must never reach the session."""

    def status(self) -> Any:
        msg = "/home/someone/secret/path"
        raise OSError(msg)


@dataclass
class _Notice:
    """One notice as the session sees it: the log push, then the channel push."""

    level: str
    data: dict[str, Any]
    meta: dict[str, str]


def _event(name: str, client: str = _ACME) -> Any:
    return _make_channel_session_message(
        CONFIG.notification_type, {"event": name, "client": client}
    )


def _record(payload: dict[str, object]) -> dict[str, str]:
    return {
        "notification_type": _NOTIFICATION_TYPE,
        "message": json.dumps(payload),
        "title": "t",
    }


def _client_record(marker: str, client: str = _ACME) -> dict[str, str]:
    return _record({"event": "task.transition", "client": client, "marker": marker})


async def _wait_until(predicate: Callable[[], bool]) -> None:
    """Poll *predicate* for up to five seconds."""
    import anyio

    for _ in range(_POLL_ATTEMPTS):
        if predicate():
            return
        await anyio.sleep(_POLL_SECONDS)
    raise AssertionError(predicate)


async def _read_notice(client: ProxyClient) -> _Notice:
    """The next log push and the channel push that follows it."""
    log_msg = await client.next_message()
    channel_msg = await client.next_message()
    assert log_msg.method == _LOG_METHOD
    assert channel_msg.method == _CHANNEL_METHOD
    assert log_msg.params["logger"] == "cw-operator"
    data = log_msg.params["data"]
    assert json.loads(channel_msg.params["content"]) == data
    return _Notice(
        level=log_msg.params["level"], data=data, meta=channel_msg.params["meta"]
    )


async def _read_relayed(client: ProxyClient) -> dict[str, Any]:
    """The next message, which must be a relayed event's channel push."""
    message = await client.next_message()
    assert message.method == _CHANNEL_METHOD
    content: dict[str, Any] = json.loads(message.params["content"])
    return content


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


def _write_clients(tmp_path: Path, *, shared: bool = False) -> dict[str, Path]:
    """Configure ``acme`` and ``globex``; *shared* gives them one workspace."""
    workspaces = {
        name: tmp_path / "ws" / ("shared" if shared else name)
        for name in (_ACME, _GLOBEX)
    }
    write_clients_yaml(
        *(ClientSpec(name, path) for name, path in workspaces.items()),
        ensure_workspaces=True,
    )
    return workspaces


def _arrange_unresolved(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make the working directory resolve to no client, three ways."""
    workspaces = _write_clients(tmp_path, shared=case == "ambiguous-cwd")
    if case == "unknown-cwd":
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        monkeypatch.chdir(elsewhere)
        return
    monkeypatch.chdir(workspaces[_ACME])
    if case == "malformed-clients-yaml":
        cw.config.clients_file().write_text("clients: [unclosed\n")


def _unknown_cwd_reason() -> str:
    """The inference refusal for the current directory, as the plan words it."""
    return (
        f"could not infer a client from {Path.cwd().resolve()}; pass -c <name>. "
        "Configured clients: acme, globex"
    )


def _proxy_records(
    caplog: pytest.LogCaptureFixture, level: int | None = None
) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == _LOGGER_NAME and (level is None or r.levelno == level)
    ]


def _run_fake(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeRegistryClient,
    script: Callable[[ProxyClient], Awaitable[None]],
    *,
    client_id: str | None = _ACME,
    dispatch_worker: bool = False,
) -> None:
    run_with_client(
        monkeypatch,
        lambda: run_operator_proxy(
            client_id, dispatch_worker=dispatch_worker, registry_client=fake.factory
        ),
        script,
    )


def _run_tools(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeRegistryClient,
    body: Callable[[ProxyClient], Awaitable[None]],
    *,
    client_id: str | None = _ACME,
    dispatch_worker: bool = False,
    notices: int = 0,
) -> None:
    """Run *body* once the proxy registered and its *notices* were read."""
    import anyio

    send, read = anyio.create_memory_object_stream[Any](_STREAM_BUFFER)
    with send, read:
        scripted_sse(monkeypatch, [Connect(read)])

        async def _script(client: ProxyClient) -> None:
            await client.handshake()
            await _wait_until(lambda: bool(fake.calls_named("put_scope")))
            for _ in range(notices):
                await _read_notice(client)
            await body(client)
            await client.close_stdin()

        _run_fake(
            monkeypatch,
            fake,
            _script,
            client_id=client_id,
            dispatch_worker=dispatch_worker,
        )


def _two_connections(
    monkeypatch: pytest.MonkeyPatch,
    memory_stream: Callable[[int], tuple[Any, Any]],
) -> tuple[Any, Any]:
    """Two scripted upstream attempts; returns their send ends (closed at teardown)."""
    first_send, first_read = memory_stream(_STREAM_BUFFER)
    second_send, second_read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(first_read), Connect(second_read)])
    return first_send, second_send


def _mark_targets(
    fake: FakeRegistryClient, name: str
) -> list[tuple[str | None, int | None]]:
    return [
        (request.ticket, request.pr)
        for request in fake.calls_named(name)
        if isinstance(request, MarkRequest)
    ]


def _put_requests(fake: FakeRegistryClient) -> list[SubscriptionRequest]:
    return [
        request
        for request in fake.calls_named("put_scope")
        if isinstance(request, SubscriptionRequest)
    ]


# ---------------------------------------------------------------------------
# Initial scope
# ---------------------------------------------------------------------------


def test_flag_beats_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspaces = _write_clients(tmp_path)
    monkeypatch.chdir(workspaces[_ACME])

    scope = resolve_initial_scope(_GLOBEX, dispatch_worker=False)

    assert (scope.client, scope.source) == (_GLOBEX, SOURCE_FLAG)
    assert not scope.unresolved


def test_env_var_is_equivalent_to_the_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspaces = _write_clients(tmp_path)
    monkeypatch.chdir(workspaces[_ACME])
    monkeypatch.setenv(CLIENT_ID_ENV, _GLOBEX)

    scope = resolve_initial_scope(None, dispatch_worker=False)

    assert (scope.client, scope.source) == (_GLOBEX, SOURCE_FLAG)


def test_client_is_inferred_from_the_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    workspaces = _write_clients(tmp_path)
    nested = workspaces[_ACME] / "sub"
    nested.mkdir()
    monkeypatch.chdir(nested)

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        scope = resolve_initial_scope(None, dispatch_worker=False)

    assert (scope.client, scope.source) == (_ACME, SOURCE_CWD)
    assert scope.reason is None
    assert _proxy_records(caplog) == []


def test_inferred_client_reaches_the_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspaces = _write_clients(tmp_path)
    monkeypatch.chdir(workspaces[_ACME])
    fake = FakeRegistryClient()
    scripted_sse(monkeypatch, [Hang()])
    replies: list[Any] = []

    async def _script(client: ProxyClient) -> None:
        replies.append(await client.handshake())
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script, client_id=None)

    instructions = replies[0].result["instructions"]
    assert "`cw dev-queue tasks -c acme`" in instructions
    assert (
        "Scope: the server filters for this session by the subscription it holds; "
        "at start that is client 'acme' (inferred from the working directory). "
        "`status` shows the current one."
    ) in instructions


@pytest.mark.parametrize(
    ("case", "reason_start"),
    [
        pytest.param("ambiguous-cwd", "cannot infer a client from", id="ambiguous-cwd"),
        pytest.param("unknown-cwd", "could not infer a client from", id="unknown-cwd"),
        pytest.param(
            "malformed-clients-yaml",
            "could not read clients.yaml: ",
            id="malformed-clients-yaml",
        ),
    ],
)
def test_unresolved_initial_scope_has_no_client_and_logs_one_error(
    case: str,
    reason_start: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _arrange_unresolved(case, tmp_path, monkeypatch)

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        scope = resolve_initial_scope(None, dispatch_worker=False)

    assert scope.client is None
    assert scope.unresolved
    assert not scope.worker
    assert scope.reason is not None
    assert scope.reason.startswith(reason_start)
    records = _proxy_records(caplog)
    assert [r.levelno for r in records] == [logging.ERROR]
    assert scope.reason in records[0].getMessage()


def test_unresolved_instructions_say_nothing_is_forwarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _arrange_unresolved("unknown-cwd", tmp_path, monkeypatch)
    scripted_sse(monkeypatch, [Hang()])
    replies: list[Any] = []

    async def _script(client: ProxyClient) -> None:
        replies.append(await client.handshake())
        await client.close_stdin()

    _run_fake(monkeypatch, FakeRegistryClient(), _script, client_id=None)

    instructions = replies[0].result["instructions"]
    assert "Scope: subscribed to nothing at start (could not infer a client" in (
        instructions
    )
    assert "nothing is forwarded until you call `subscribe`." in instructions
    assert "`cw dev-queue tasks`" in instructions


def test_dispatch_worker_subscribes_to_nothing_at_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    workspaces = _write_clients(tmp_path)
    monkeypatch.chdir(workspaces[_ACME])
    monkeypatch.setenv(CLIENT_ID_ENV, _ACME)

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        scope = resolve_initial_scope(_ACME, dispatch_worker=True)

    assert scope.client is None
    assert scope.worker
    assert not scope.unresolved
    assert scope.reason == _WORKER_REASON
    assert [r.levelno for r in _proxy_records(caplog)] == [logging.WARNING]


def test_nested_workspace_warning_stays_at_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    outer = tmp_path / "ws" / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    write_clients_yaml(ClientSpec(_ACME, outer), ClientSpec(_GLOBEX, inner))
    monkeypatch.chdir(inner)

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        scope = resolve_initial_scope(None, dispatch_worker=False)

    assert scope.client == _GLOBEX
    assert len(scope.warnings) == 1
    assert [r.levelno for r in _proxy_records(caplog)] == [logging.WARNING]


# ---------------------------------------------------------------------------
# Connect: URL and ordering
# ---------------------------------------------------------------------------


def test_sse_url_carries_the_connection_id_and_no_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient()

    url = capture_sse_url(
        monkeypatch,
        lambda: run_operator_proxy(
            _ACME, dispatch_worker=False, registry_client=fake.factory
        ),
    )

    assert re.fullmatch(r"[0-9a-f]{32}", fake.connection_id)
    assert fake.base_url == _DUMMY_URL
    assert url == f"{_DUMMY_URL}{CONFIG.sse_path}?connection_id={fake.connection_id}"
    assert "client" not in url.replace("connection_id", "")


def test_put_follows_initialized_and_precedes_the_first_relayed_event(
    memory_stream: Callable[[int], tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anyio

    send, read = memory_stream(_STREAM_BUFFER)
    fake = _ProbedFake(probe=lambda: send.statistics().current_buffer_used)
    sse = scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.initialize()
        send.send_nowait(_event("buffered.first"))
        await _wait_until(lambda: bool(sse.urls))
        await anyio.sleep(0.05)
        assert fake.calls_named("put_scope") == []
        await client.initialized()
        assert (await _read_relayed(client))["event"] == "buffered.first"
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)
    send.close()

    # The event was still unread in the stream when the PUT ran.
    assert fake.probed == [1]
    assert len(_put_requests(fake)) == 1


def test_reconnect_puts_before_the_notice_and_never_resends_marks(
    memory_stream: Callable[[int], tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient()
    first_send, second_send = _two_connections(monkeypatch, memory_stream)

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(fake.calls_named("put_scope")))
        _, is_error = await _call_tool(client, "mark", {"pr": 7})
        assert not is_error
        first_send.close()
        assert (await _read_notice(client)).data["event"] == "upstream_disconnected"
        reconnected = await _read_notice(client)
        assert reconnected.data["event"] == "upstream_reconnected"
        assert reconnected.data["message"].endswith(f" {_CLIENT_NOTE}")
        assert reconnected.data["client"] == _ACME
        # The second PUT was answered before the notice was sent.
        assert len(fake.calls_named("put_scope")) == 2
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)
    second_send.close()

    assert [r.client for r in _put_requests(fake)] == [_ACME, _ACME]
    assert len(fake.calls_named("mark")) == 1


def test_subscribe_survives_a_reconnect(
    monkeypatch: pytest.MonkeyPatch,
    memory_stream: Callable[[int], tuple[Any, Any]],
) -> None:
    fake = FakeRegistryClient()
    first_send, second_send = _two_connections(monkeypatch, memory_stream)

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(fake.calls_named("put_scope")))
        result, is_error = await _call_tool(
            client,
            "subscribe",
            {"client": _GLOBEX, "lanes": ["fast"], "tickets": ["#5"]},
        )
        assert not is_error
        assert result["connection_id"] == short_id(fake.connection_id)
        assert (result["client"], result["lanes"], result["tickets"]) == (
            _GLOBEX,
            ["fast"],
            ["5"],
        )
        first_send.close()
        await _read_notice(client)
        reconnected = await _read_notice(client)
        assert reconnected.data["event"] == "upstream_reconnected"
        assert reconnected.data["client"] == _GLOBEX
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)
    second_send.close()

    assert [(r.client, r.lanes, r.tickets) for r in _put_requests(fake)] == [
        (_ACME, [], []),
        (_GLOBEX, ["fast"], ["5"]),
        (_GLOBEX, ["fast"], ["5"]),
    ]


# ---------------------------------------------------------------------------
# The registration table
# ---------------------------------------------------------------------------


def test_accepted_registration_with_a_client_pushes_nothing(
    memory_stream: Callable[[int], tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient()
    send, read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(fake.calls_named("put_scope")))
        send.send_nowait(_event("probe.one"))
        # A notice would arrive ahead of the event.
        assert (await _read_relayed(client))["event"] == "probe.one"
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)
    send.close()


def test_accepted_registration_without_a_client_pushes_empty_once(
    memory_stream: Callable[[int], tuple[Any, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _arrange_unresolved("unknown-cwd", tmp_path, monkeypatch)
    reason = _unknown_cwd_reason()
    fake = FakeRegistryClient()
    first_send, second_send = _two_connections(monkeypatch, memory_stream)

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        notice = await _read_notice(client)
        assert notice.level == "error"
        assert notice.data == {
            "event": "subscription_empty",
            "client": None,
            "reason": reason,
            "message": _EMPTY_REASON_TEMPLATE.format(reason=reason),
        }
        assert notice.meta == {"event_type": "subscription_empty"}
        first_send.close()
        assert (await _read_notice(client)).data["event"] == "upstream_disconnected"
        reconnected = await _read_notice(client)
        assert reconnected.data["event"] == "upstream_reconnected"
        assert reconnected.data["message"].endswith(f" {_EMPTY_NOTE}")
        # Pushed once per process: the second registration adds no second one.
        second_send.send_nowait(_event("after.reconnect", client="other"))
        assert (await _read_relayed(client))["event"] == "after.reconnect"
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script, client_id=None)
    second_send.close()

    assert [r.client for r in _put_requests(fake)] == [None, None]


def test_worker_registration_pushes_empty_at_warning(
    memory_stream: Callable[[int], tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = FakeRegistryClient()
    send, read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        notice = await _read_notice(client)
        assert notice.level == "warning"
        assert notice.data == {
            "event": "subscription_empty",
            "client": None,
            "reason": _WORKER_REASON,
            "message": (
                "cw-operator: this session is subscribed to nothing, so no operator "
                f"events are forwarded. Reason: {_WORKER_REASON}."
            ),
        }
        assert notice.meta == {"event_type": "subscription_empty"}
        await client.close_stdin()

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        _run_fake(monkeypatch, fake, _script, client_id=_ACME, dispatch_worker=True)
    send.close()

    assert [r.client for r in _put_requests(fake)] == [None]
    assert [r.levelno for r in _proxy_records(caplog)] == [logging.WARNING]
    assert _proxy_records(caplog, logging.ERROR) == []


@pytest.mark.parametrize(
    ("status", "code"),
    [
        pytest.param(422, "unknown_client", id="422"),
        pytest.param(400, "invalid_request", id="400"),
        pytest.param(503, "config_unavailable", id="503"),
    ],
)
def test_rejected_registration_pushes_the_rejection_and_keeps_relaying(
    memory_stream: Callable[[int], tuple[Any, Any]],
    status: int,
    code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient(
        put_results=[RegistryError(code, _UNKNOWN_CLIENT_DETAIL, status=status)]
    )
    send, read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        notice = await _read_notice(client)
        assert notice.level == "error"
        assert notice.data == {
            "event": "subscription_rejected",
            "client": _ACME,
            "error": code,
            "detail": _UNKNOWN_CLIENT_DETAIL,
            "message": (
                "cw-operator: connected to the channel server, but it rejected this "
                "session's subscription to client 'acme' "
                f"({code}: {_UNKNOWN_CLIENT_DETAIL}). Nothing is forwarded to this "
                "session. Call subscribe with a valid client and lanes."
            ),
        }
        assert notice.meta == {"event_type": "subscription_rejected", "client": _ACME}
        # The gate stays open: a later subscribe must be able to deliver.
        send.send_nowait(_event("still.relayed"))
        assert (await _read_relayed(client))["event"] == "still.relayed"
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)
    send.close()


def test_rejected_registration_sends_no_reconnect_notice(
    memory_stream: Callable[[int], tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rejection = RegistryError("unknown_client", _UNKNOWN_CLIENT_DETAIL, status=422)
    fake = FakeRegistryClient(put_results=[rejection, rejection])
    first_send, second_send = _two_connections(monkeypatch, memory_stream)

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        assert (await _read_notice(client)).data["event"] == "subscription_rejected"
        first_send.close()
        assert (await _read_notice(client)).data["event"] == "upstream_disconnected"
        assert (await _read_notice(client)).data["event"] == "subscription_rejected"
        # reconnect_note() is None after a rejection: no upstream_reconnected.
        second_send.send_nowait(_event("after.reject"))
        assert (await _read_relayed(client))["event"] == "after.reject"
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)
    second_send.close()


def _unsupported() -> RegistryError:
    return RegistryError(
        SERVER_UNSUPPORTED,
        f"the channel server at {_DUMMY_URL} has no subscription routes",
        status=404,
    )


def _unsupported_message(client_flag: str) -> str:
    return (
        f"cw-operator: the channel server at {_DUMMY_URL} has no subscription "
        "routes (it is an older cw). No operator events are forwarded to this "
        "session until `cw queue-channel serve` is restarted; the proxy then "
        "registers on its own. Read current state at its source: "
        f"`cw dev-queue tasks{client_flag}`."
    )


async def _assert_stream_consumed_and_not_forwarded(
    client: ProxyClient, send: Any
) -> None:
    import anyio

    send.send_nowait(_event("while.shut"))
    await _wait_until(lambda: send.statistics().current_buffer_used == 0)
    await anyio.sleep(0.05)
    assert client.drain_nowait() == []


def test_old_server_pushes_unsupported_and_shuts_the_gate(
    memory_stream: Callable[[int], tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient(put_results=[_unsupported()])
    send, read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        notice = await _read_notice(client)
        assert notice.level == "error"
        assert notice.data == {
            "event": "subscription_unsupported",
            "client": _ACME,
            "message": _unsupported_message(" -c acme"),
        }
        assert notice.meta == {
            "event_type": "subscription_unsupported",
            "client": _ACME,
        }
        await _assert_stream_consumed_and_not_forwarded(client, send)
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)
    send.close()


def test_old_server_with_an_unresolved_client_pushes_unsupported_then_empty(
    memory_stream: Callable[[int], tuple[Any, Any]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _arrange_unresolved("ambiguous-cwd", tmp_path, monkeypatch)
    fake = FakeRegistryClient(put_results=[_unsupported()])
    send, read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        unsupported = await _read_notice(client)
        assert unsupported.level == "error"
        assert unsupported.data == {
            "event": "subscription_unsupported",
            "client": None,
            "message": _unsupported_message(""),
        }
        assert unsupported.meta == {"event_type": "subscription_unsupported"}
        empty = await _read_notice(client)
        assert empty.level == "error"
        assert empty.data["event"] == "subscription_empty"
        assert empty.data["client"] is None
        assert empty.meta == {"event_type": "subscription_empty"}
        await _assert_stream_consumed_and_not_forwarded(client, send)
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script, client_id=None)
    send.close()


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            RegistryError(SERVER_UNREACHABLE, "cannot reach it"), id="unreachable"
        ),
        pytest.param(
            RegistryError("unknown_connection", "no live connection", status=409),
            id="conflict",
        ),
        pytest.param(
            RegistryError(BAD_REPLY, "unreadable reply", status=200), id="bad-reply"
        ),
    ],
)
def test_transport_failure_reports_the_loss_and_retries(
    memory_stream: Callable[[int], tuple[Any, Any]],
    error: RegistryError,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient(put_results=[error])
    _send, read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        lost = await _read_notice(client)
        assert lost.level == "error"
        assert lost.data == {
            "event": "upstream_disconnected",
            "client": _ACME,
            "message": (
                "cw-operator: not connected to the channel server at "
                f"{_DUMMY_URL}/sse/operator/; no events are arriving. Retrying with "
                "backoff."
            ),
        }
        back = await _read_notice(client)
        assert back.data["event"] == "upstream_reconnected"
        assert len(fake.calls_named("put_scope")) == 2
        await client.close_stdin()

    _run_fake(monkeypatch, fake, _script)


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def test_tools_list_has_the_four_tools_with_the_planned_texts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _body(client: ProxyClient) -> None:
        reply = await _rpc(client, "tools/list", {}, skipped=None)
        tools = {tool["name"]: tool for tool in reply.result["tools"]}
        assert list(tools) == ["subscribe", "status", "mark", "unmark"]
        for name, description in _DESCRIPTIONS.items():
            assert tools[name]["description"] == description
            assert tools[name]["inputSchema"]["additionalProperties"] is False
        assert tools["subscribe"]["inputSchema"]["required"] == ["client"]
        assert tools["status"]["inputSchema"]["properties"] == {}
        for name in ("mark", "unmark"):
            properties = tools[name]["inputSchema"]["properties"]
            assert properties == {
                "ticket": {"type": "string"},
                "pr": {"type": "integer", "minimum": 1},
            }
            assert "oneOf" not in tools[name]["inputSchema"]

    _run_tools(monkeypatch, FakeRegistryClient(), _body)


def test_subscribe_replaces_the_scope_and_returns_the_server_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient()

    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(
            client,
            "subscribe",
            {"client": _GLOBEX, "lanes": ["fast", "default"], "tickets": ["#12"]},
        )
        assert not is_error
        assert result["connection_id"] == short_id(fake.connection_id)
        assert result["client"] == _GLOBEX
        assert result["lanes"] == ["default", "fast"]
        assert result["tickets"] == ["12"]

    _run_tools(monkeypatch, fake, _body)

    assert [(r.client, r.lanes, r.tickets) for r in _put_requests(fake)] == [
        (_ACME, [], []),
        (_GLOBEX, ["fast", "default"], ["12"]),
    ]


def test_status_returns_the_view_with_no_note_when_subscribed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, "status", {})
        assert not is_error
        assert result["subscription"]["client"] == _ACME
        assert result["rows"] == []
        assert result["peers"] == []
        assert result["note"] is None

    _run_tools(monkeypatch, FakeRegistryClient(), _body)


def test_mark_and_unmark_return_the_session_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient()

    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, "mark", {"ticket": "#12"})
        assert not is_error
        assert [(m["client"], m["ticket"], m["pr"]) for m in result["marks"]] == [
            (_ACME, "12", None)
        ]
        result, is_error = await _call_tool(client, "mark", {"pr": 5})
        assert [(m["ticket"], m["pr"]) for m in result["marks"]] == [
            ("12", None),
            (None, 5),
        ]
        result, is_error = await _call_tool(client, "unmark", {"ticket": "12"})
        assert not is_error
        assert [(m["ticket"], m["pr"]) for m in result["marks"]] == [(None, 5)]

    _run_tools(monkeypatch, fake, _body)

    assert _mark_targets(fake, "mark") == [("12", None), (None, 5)]
    assert _mark_targets(fake, "unmark") == [("12", None)]


@pytest.mark.parametrize(
    ("tool", "arguments", "detail"),
    [
        pytest.param(
            "subscribe", {}, "client: a client name is required", id="no-client"
        ),
        pytest.param(
            "subscribe",
            {"client": 5},
            "client: a client name is required",
            id="client-not-text",
        ),
        pytest.param(
            "subscribe", {"client": _ACME, "extra": 1}, "extra: ", id="extra-key"
        ),
        pytest.param(
            "subscribe", {"client": "  "}, "client is blank", id="blank-client"
        ),
        pytest.param(
            "mark",
            {"ticket": "1", "pr": 2},
            "pass exactly one of ticket or pr",
            id="mark-both",
        ),
        pytest.param("mark", {}, "pass exactly one of ticket or pr", id="mark-neither"),
        pytest.param(
            "mark", {"pr": 0}, "pr must be a positive PR number", id="pr-zero"
        ),
        pytest.param("unmark", {"pr": "5"}, "pr: ", id="pr-text"),
        pytest.param(
            "unmark", {"ticket": "#"}, "ticket id is blank", id="blank-ticket"
        ),
        pytest.param(
            "status", {"x": 1}, "status takes no arguments", id="status-argument"
        ),
        pytest.param("bogus", {}, "no tool named 'bogus'", id="unknown-tool"),
    ],
)
def test_argument_errors_are_invalid_arguments_and_reach_no_server(
    tool: str, arguments: dict[str, Any], detail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeRegistryClient()

    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, tool, arguments)
        assert is_error
        assert result["error"] == "invalid_arguments"
        assert detail in result["detail"]
        assert set(result) == {"error", "detail"}

    _run_tools(monkeypatch, fake, _body)

    assert [name for name, _ in fake.calls] == ["put_scope"]


_UNREACHABLE = RegistryError(
    SERVER_UNREACHABLE,
    f"cannot reach the channel server at {_DUMMY_URL} (ConnectionRefusedError)",
)


@pytest.mark.parametrize("tool", ["status", "mark", "unmark"])
def test_unreachable_server_is_an_error_not_an_empty_result(
    tool: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeRegistryClient(status_result=_UNREACHABLE, mark_error=_UNREACHABLE)

    async def _body(client: ProxyClient) -> None:
        arguments = {} if tool == "status" else {"pr": 3}
        result, is_error = await _call_tool(client, tool, arguments)
        assert is_error
        assert result == {"error": "server_unreachable", "detail": _UNREACHABLE.detail}

    _run_tools(monkeypatch, fake, _body)


def test_unknown_connection_says_the_proxy_is_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient(
        status_result=RegistryError(
            "unknown_connection",
            "no live cw-operator connection has this id",
            status=409,
        )
    )

    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, "status", {})
        assert is_error
        assert result == {
            "error": "unknown_connection",
            "detail": "not connected; the proxy is retrying",
        }

    _run_tools(monkeypatch, fake, _body)


def test_unexpected_tool_failure_hides_the_exception_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, "status", {})
        assert is_error
        assert result == {
            "error": "bad_reply",
            "detail": "the tool failed; see the cw-operator proxy log",
        }

    with caplog.at_level(logging.WARNING, logger=_LOGGER_NAME):
        _run_tools(monkeypatch, _CrashingFake(), _body)

    records = _proxy_records(caplog)
    assert [(r.levelno, r.getMessage()) for r in records] == [
        (logging.WARNING, "cw-operator: tool status failed: OSError")
    ]


def test_status_note_after_a_rejection_clears_on_subscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient(
        put_results=[
            RegistryError("unknown_client", _UNKNOWN_CLIENT_DETAIL, status=422)
        ]
    )

    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, "status", {})
        assert not is_error
        assert result["note"] == (
            "The last registration was rejected (unknown_client: "
            f"{_UNKNOWN_CLIENT_DETAIL}). `subscription` is what the server holds "
            "now and `rows` covers only that. Call subscribe with a valid client "
            "and lanes."
        )
        _, is_error = await _call_tool(client, "subscribe", {"client": _ACME})
        assert not is_error
        result, _ = await _call_tool(client, "status", {})
        assert result["note"] is None

    _run_tools(monkeypatch, fake, _body, notices=1)


def test_worker_status_note_and_subscribe_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeRegistryClient()

    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, "status", {})
        assert not is_error
        assert result["note"] == (
            "Subscribed to nothing: this is a dispatched worker session, which does "
            "not subscribe. `rows` is empty because there is no scope, not because "
            "nothing is parked."
        )
        assert result["rows"] == []
        result, is_error = await _call_tool(client, "subscribe", {"client": _ACME})
        assert is_error
        assert result == {
            "error": "worker_session",
            "detail": "this is a dispatched worker session, which does not subscribe",
        }

    _run_tools(
        monkeypatch, fake, _body, client_id=None, dispatch_worker=True, notices=1
    )

    assert len(fake.calls_named("put_scope")) == 1


def test_empty_status_note_names_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _arrange_unresolved("unknown-cwd", tmp_path, monkeypatch)
    reason = _unknown_cwd_reason()

    async def _body(client: ProxyClient) -> None:
        result, is_error = await _call_tool(client, "status", {})
        assert not is_error
        assert result["note"] == (
            f"Subscribed to nothing: {reason}. No events are forwarded, and `rows` "
            "is empty because there is no scope, not because nothing is parked. "
            "Call subscribe."
        )

    _run_tools(monkeypatch, FakeRegistryClient(), _body, client_id=None, notices=1)


def test_stdin_eof_exits_while_a_status_call_hangs(
    memory_stream: Callable[[int], tuple[Any, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp import types
    from mcp.shared.message import SessionMessage

    gate = threading.Event()
    fake = FakeRegistryClient(status_gate=gate)
    send, read = memory_stream(_STREAM_BUFFER)
    scripted_sse(monkeypatch, [Connect(read)])

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: bool(fake.calls_named("put_scope")))
        await client.send(
            SessionMessage(
                message=types.JSONRPCRequest(
                    jsonrpc="2.0",
                    id=next(_REQUEST_IDS),
                    method="tools/call",
                    params={"name": "status", "arguments": {}},
                )
            )
        )
        await _wait_until(lambda: bool(fake.calls_named("status")))
        await client.close_stdin()

    try:
        _run_fake(monkeypatch, fake, _script)
    finally:
        gate.set()
        send.close()


# ---------------------------------------------------------------------------
# Live server: the real client against the real routes
# ---------------------------------------------------------------------------


def _live_app(*, subscription_routes: bool = True) -> tuple[Any, SubscriptionRegistry]:
    from starlette.applications import Starlette

    registry = SubscriptionRegistry()
    routes = build_operator_routes(registry)
    if subscription_routes:
        routes = [*routes, *build_subscription_routes(registry)]
    return Starlette(routes=routes), registry


def _run_live(
    monkeypatch: pytest.MonkeyPatch,
    server: LiveAsgiServer,
    script: Callable[[ProxyClient], Awaitable[None]],
    *,
    client_id: str | None = None,
) -> None:
    monkeypatch.setenv(BASE_URL_ENV, server.base_url)
    run_with_client(
        monkeypatch,
        lambda: run_operator_proxy(client_id, dispatch_worker=False),
        script,
        deadline=30,
    )


async def _settle() -> None:
    """Wait until the operator route has drained and shaped everything sent."""
    import anyio

    await _wait_until(lambda: all(q.empty() for q in operator_events._subscribers))
    await anyio.sleep(0.2)


@pytest.mark.parametrize(
    "case",
    [
        pytest.param("ambiguous-cwd", id="ambiguous-cwd"),
        pytest.param("unknown-cwd", id="unknown-cwd"),
        pytest.param("malformed-clients-yaml", id="malformed-clients-yaml"),
    ],
)
def test_unresolved_initial_client_forwards_nothing_and_logs_error(
    case: str,
    tmp_path: Path,
    tmp_events_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _arrange_unresolved(case, tmp_path, monkeypatch)
    app, _registry = _live_app()

    async def _script(client: ProxyClient) -> None:
        import anyio

        await client.handshake()
        notice = await _read_notice(client)
        assert notice.level == "error"
        assert notice.data["event"] == "subscription_empty"
        assert notice.data["client"] is None
        assert notice.meta == {"event_type": "subscription_empty"}

        broadcast(_client_record("acme-before-subscribe"))
        broadcast(
            _record(
                {"event": "pr.registered", "pr_url": "https://example.test/o/r/pull/9"}
            )
        )
        await _settle()
        await anyio.sleep(0.3)
        assert client.drain_nowait() == []

        if case == "malformed-clients-yaml":
            _write_clients(tmp_path)
        result, is_error = await _call_tool(client, "subscribe", {"client": _ACME})
        assert not is_error
        assert result["client"] == _ACME

        broadcast(_client_record("acme-after-subscribe"))
        assert (await _read_relayed(client))["marker"] == "acme-after-subscribe"
        await client.close_stdin()

    with (
        LiveAsgiServer(app) as server,
        caplog.at_level(logging.WARNING, logger=_LOGGER_NAME),
    ):
        _run_live(monkeypatch, server, _script)

    unresolved = [r for r in _proxy_records(caplog) if "unresolved" in r.getMessage()]
    assert [r.levelno for r in unresolved] == [logging.ERROR]


def test_live_tools_round_trip_against_the_real_routes(
    tmp_path: Path, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_clients(tmp_path)
    app, registry = _live_app()

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: any(c.registered for c in registry.snapshot()))

        marked, is_error = await _call_tool(client, "mark", {"pr": 7})
        assert not is_error
        assert [(m["client"], m["pr"]) for m in marked["marks"]] == [(_ACME, 7)]
        status, is_error = await _call_tool(client, "status", {})
        assert not is_error
        assert status["subscription"]["client"] == _ACME
        assert [m["pr"] for m in status["subscription"]["marks"]] == [7]
        assert status["note"] is None
        unmarked, _ = await _call_tool(client, "unmark", {"pr": 7})
        assert unmarked == {"marks": []}

        refused, is_error = await _call_tool(client, "subscribe", {"client": "nobody"})
        assert is_error
        assert refused["error"] == "unknown_client"
        # The refusal left the previous scope in place.
        status, _ = await _call_tool(client, "status", {})
        assert status["subscription"]["client"] == _ACME
        await client.close_stdin()

    with LiveAsgiServer(app) as server:
        _run_live(monkeypatch, server, _script, client_id=_ACME)


def test_live_old_server_without_subscription_routes_is_reported(
    tmp_path: Path, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_clients(tmp_path)
    app, _registry = _live_app(subscription_routes=False)

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        notice = await _read_notice(client)
        assert notice.level == "error"
        assert notice.data["event"] == "subscription_unsupported"
        assert notice.data["client"] == _ACME
        assert "`cw dev-queue tasks -c acme`" in notice.data["message"]
        result, is_error = await _call_tool(client, "status", {})
        assert is_error
        assert result["error"] == "server_unsupported"
        await client.close_stdin()

    with LiveAsgiServer(app) as server:
        _run_live(monkeypatch, server, _script, client_id=_ACME)


def test_two_live_sessions_each_receive_only_their_own_scope(
    tmp_path: Path, tmp_events_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_clients(tmp_path)
    app, registry = _live_app()

    async def _script(client: ProxyClient) -> None:
        import anyio
        from mcp.client.sse import sse_client

        await client.handshake()
        await _wait_until(
            lambda: any(c.client == _ACME and c.registered for c in registry.snapshot())
        )
        other_id = uuid.uuid4().hex
        other_url = f"{server.base_url}{CONFIG.sse_path}?connection_id={other_id}"
        async with sse_client(other_url) as (other_read, _other_write):
            other_api = RegistryClient(server.base_url, other_id)
            await anyio.to_thread.run_sync(
                other_api.put_scope,
                SubscriptionRequest(client=_GLOBEX, lanes=[], tickets=[]),
            )
            broadcast(_client_record("only-globex", client=_GLOBEX))
            broadcast(_client_record("only-acme", client=_ACME))
            await _settle()

            assert (await _read_relayed(client))["marker"] == "only-acme"
            other_item = await _next_item(other_read)
            envelope = other_item.message.params["data"]
            assert json.loads(envelope["message"])["marker"] == "only-globex"
            assert client.drain_nowait() == []
            # Nothing else is coming for the other session either.
            extra: list[Any] = []
            with anyio.move_on_after(0.3):
                extra.append(await other_read.receive())
            assert extra == []
        await client.close_stdin()

    with LiveAsgiServer(app) as server:
        _run_live(monkeypatch, server, _script, client_id=_ACME)


def _assert_no_record_holds(
    records: list[logging.LogRecord], connection_id: str
) -> None:
    """*connection_id* is in no record's message, arguments or traceback text.

    uvicorn's own records are skipped: the fake server shares this process, and
    the real one has its own filter.
    """
    formatter = logging.Formatter()
    for record in records:
        if record.name.startswith("uvicorn"):
            continue
        rendered = f"{formatter.format(record)} {record.args!r} {record.exc_text}"
        assert connection_id not in rendered, record.name


def test_live_unavailable_server_never_logs_a_full_connection_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route

    _write_clients(tmp_path)
    monkeypatch.setattr(base, "_RECONNECT_INITIAL_SECONDS", 0)
    monkeypatch.setattr(base, "_RECONNECT_CAP_SECONDS", 0)
    seen: list[str] = []
    # Set on the server's loop, read from the client's: a thread event.
    parked = threading.Event()

    async def _unavailable(request: Any) -> PlainTextResponse:
        import anyio

        seen.append(request.query_params["connection_id"])
        if len(seen) > _FAILURES_BEFORE_PARK:
            # Park the next attempt with its connection open until the client
            # goes. With a zero reconnect delay the proxy is otherwise always
            # mid-connect, and the stdin-EOF cancel can land after asyncio
            # built the transport but before anyio wrapped it, which leaks the
            # transport (#4350). The deadline only turns a hang into a failure.
            parked.set()
            with anyio.move_on_after(_PARK_DEADLINE_SECONDS):
                while (await request.receive())["type"] != "http.disconnect":
                    pass
        return PlainTextResponse("down", status_code=503)

    app = Starlette(routes=[Route(CONFIG.sse_path, _unavailable)])
    pushed: list[str] = []

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        log_push = await client.next_message()
        channel_push = await client.next_message()
        pushed.extend((str(log_push.params), str(channel_push.params)))
        # A second failure is logged on the DEBUG path, with its traceback.
        # Close stdin only once the fourth request is parked, so the cancel
        # cannot land during a connection attempt.
        await _wait_until(parked.is_set)
        await client.close_stdin()

    caplog.set_level(logging.DEBUG)
    with LiveAsgiServer(app) as server:
        _run_live(monkeypatch, server, _script, client_id=_ACME)

    full = seen[0]
    assert len(full) == 32
    _assert_no_record_holds(caplog.records, full)
    assert full not in " ".join(pushed)
    messages = [record.getMessage() for record in caplog.records]
    short = f"connection_id={short_id(full)}'"
    assert any("upstream unavailable" in m and short in m for m in messages)
    assert any("ended (HTTPStatusError" in m and short in m for m in messages)
    tracebacks = [
        record.exc_text
        for record in caplog.records
        if record.name == base.__name__ and record.exc_text
    ]
    assert len(tracebacks) >= 2  # logger.exception, then the DEBUG detail
    assert all(short in text for text in tracebacks)


def test_live_verbose_connect_never_logs_a_full_connection_id(
    tmp_path: Path,
    tmp_events_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _write_clients(tmp_path)
    app, registry = _live_app()
    seen: list[str] = []

    async def _script(client: ProxyClient) -> None:
        await client.handshake()
        await _wait_until(lambda: any(c.registered for c in registry.snapshot()))
        seen.extend(c.connection_id for c in registry.snapshot())
        await client.close_stdin()

    caplog.set_level(logging.INFO)
    with LiveAsgiServer(app) as server:
        _run_live(monkeypatch, server, _script, client_id=_ACME)

    [full] = seen
    _assert_no_record_holds(caplog.records, full)
    requests = [r.getMessage() for r in caplog.records if r.name == "httpx2"]
    assert any(f'connection_id={short_id(full)} "HTTP/1.1 200' in m for m in requests)


async def _next_item(read: Any) -> Any:
    """The next notification an SSE client received, skipping read errors."""
    import anyio

    with anyio.fail_after(5):
        while True:
            item = await read.receive()
            if not isinstance(item, Exception):
                return item
