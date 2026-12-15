"""Protocol-level clients. No hosted models, live queues or outbound requests."""

from __future__ import annotations

import importlib
import json
import os
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cw.cli import main
from cw.exceptions import CwError
from cw.models import QueueItemStatus, TicketTask
from tests._shared.channel_proxy import (
    Connect,
    Fail,
    ProxyClient,
    _make_channel_session_message,
    record_sleeps,
    run_with_client,
    scripted_sse,
)
from tests._ticket_view_helpers import seed_queue, write_lane_client

if TYPE_CHECKING:
    from pathlib import Path

pytest.importorskip("mcp")
anyio = pytest.importorskip("anyio")
proxy = importlib.import_module("cw.operator_mcp")

_CLIENT = "acme"
_TICKET = "ACM-1"
_SCOPE = {"ticket_id": _TICKET, "client": _CLIENT}
_EVENT = "session.needs_attention"


def _event(event: str = _EVENT, **fields: Any) -> Any:
    return _make_channel_session_message(
        "cw-operator-event", {"event": event, **_SCOPE, **fields}
    )


async def _rpc(client: ProxyClient, method: str, **params: Any) -> dict[str, Any]:
    from mcp.shared.message import SessionMessage
    from mcp.types import JSONRPCRequest

    await client.send(
        SessionMessage(
            message=JSONRPCRequest(jsonrpc="2.0", method=method, params=params, id=1)
        )
    )
    return (await client.next_message()).result


class _Tools:
    def view(self, ticket: str) -> dict[str, str]:
        if ticket == "unavailable":
            msg = "private path"
            raise OSError(msg)
        if ticket != _TICKET:
            msg = "private ticket"
            raise CwError(msg)
        return {"ticket": ticket, "revision": "a" * 64}

    def action(self, **kwargs: str) -> dict[str, str]:
        return kwargs


def test_tools_roundtrip_and_no_unsolicited_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    upstream = scripted_sse(monkeypatch, [Fail(OSError())])
    operator = _Tools()

    async def script(client: ProxyClient) -> None:
        result = (await client.handshake()).result
        assert "unsupported" in result["instructions"]
        assert "claude/channel" not in str(result["capabilities"])
        tools = (await _rpc(client, "tools/list"))["tools"]
        assert [tool["name"] for tool in tools] == ["ticket_view", "ticket_action"]
        view = await _rpc(
            client, "tools/call", name="ticket_view", arguments={"ticket": _TICKET}
        )
        assert json.loads(view["content"][0]["text"]) == operator.view(_TICKET)
        args = {**operator.view(_TICKET), "action": "retry_role", "request_id": "r1"}
        action = await _rpc(client, "tools/call", name="ticket_action", arguments=args)
        assert json.loads(action["content"][0]["text"]) == operator.action(**args)
        for name, invalid in (
            ("unknown", {}),
            ("ticket_action", {**args, "action": "approve"}),
            ("ticket_action", {**args, "request_id": 1}),
            ("ticket_view", {"ticket": _TICKET, "token": "unexpected"}),
            ("ticket_view", {"ticket": "wrong"}),
            ("ticket_view", {"ticket": "unavailable"}),
        ):
            error = await _rpc(client, "tools/call", name=name, arguments=invalid)
            assert error["isError"]
            assert "private" not in str(error)
        assert not upstream.calls
        await client.close_stdin()

    run_with_client(monkeypatch, lambda: proxy.run_proxy(operator), script)


class _Subscription:
    client = _CLIENT
    ticket = _TICKET

    def __init__(self) -> None:
        self.deliveries: list[bool] = []

    def deliver(self, send: Any) -> None:
        self.deliveries.append(
            send(
                {
                    "client": self.client,
                    "ticket": self.ticket,
                    "revision": "abc",
                    "reason": "blocked",
                    "private": "hidden",
                }
            )
        )


def test_scoped_event_hints() -> None:
    operator = _Subscription()
    for item in (
        ValueError(),
        _event(client="wrong"),
        _event(ticket_id="wrong"),
        _event("session.started"),
        _event("task.transition", new_status="running"),
        _event(
            "session.needs_attention.digest", entries=[None, {}, {"client": "wrong"}]
        ),
    ):
        assert not proxy._relevant(item, operator)
    assert proxy._relevant(_event("task.transition", new_status="completed"), operator)
    assert proxy._relevant(
        _event("session.needs_attention.digest", entries=[_SCOPE]), operator
    )


def test_disconnect_does_not_acknowledge() -> None:
    operator = _Subscription()
    write, read = anyio.create_memory_object_stream(0)
    read.close()
    with write:
        anyio.run(proxy._deliver, operator, write)
    assert operator.deliveries == [False]


def test_reconciliation_on_attach_and_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operator = _Subscription()
    first, stream = anyio.create_memory_object_stream(1)
    second, next_stream = anyio.create_memory_object_stream(1)
    sleeps = record_sleeps(monkeypatch)
    upstream = scripted_sse(
        monkeypatch, [Connect(stream), Fail(OSError()), Connect(next_stream)]
    )

    async def script(client: ProxyClient) -> None:
        handshake = (await client.handshake()).result
        assert "claude/channel" in handshake["capabilities"]["experimental"]
        msg = await client.next_message()
        assert msg.method == "notifications/claude/channel"
        assert "hidden" not in str(msg.params)
        await first.aclose()
        assert (await client.next_message()).params == msg.params
        assert sleeps == [1, 2]
        assert upstream.calls == 3
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: proxy.run_proxy(operator, adapter="claude"), script
    )
    second.close()
    stream.close()
    next_stream.close()


def test_handoff_to_idle_receiver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cw.operator_continuity import Operator

    write_lane_client(_CLIENT, tmp_path)
    task = TicketTask(**_SCOPE, status=QueueItemStatus.RUNNING)
    seed_queue([task])
    former = Operator.grant(_CLIENT, _TICKET, "x" * 48, outcomes=True)
    active = Operator.grant(_CLIENT, _TICKET, "y" * 48, outcomes=True)
    send, stream = anyio.create_memory_object_stream(0)
    scripted_sse(monkeypatch, [Connect(stream)])
    reconciled, observed = anyio.create_memory_object_stream(10)
    deliver = Operator.deliver

    def measured(self: Operator, callback: Any) -> None:
        deliver(self, callback)
        anyio.from_thread.run_sync(reconciled.send_nowait, self.ticket)

    monkeypatch.setattr(Operator, "deliver", measured)

    async def script(client: ProxyClient) -> None:
        await client.handshake()
        await observed.receive()
        await send.send(_event("task.transition", new_status="running"))
        await send.send(_event(client="other"))
        await send.send(_event(ticket_id="other"))
        task.status = QueueItemStatus.BLOCKED_ON_USER
        task.blocked_reason = "private diagnostic"
        seed_queue([task])
        await send.send(_event(next_command="private command"))
        message = await client.next_message()
        assert message.method == "notifications/claude/channel"
        content = json.loads(message.params["content"])
        assert set(content) == {"client", "ticket", "revision", "reason"}
        assert content["ticket"] == _TICKET
        assert "private" not in str(message.params)
        await observed.receive()
        await send.send(_event())
        await observed.receive()
        assert client.drain_nowait() == []
        assert not observed.statistics().current_buffer_used
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: proxy.run_proxy(active, adapter="claude"), script
    )
    send.close()
    stream.close()
    reconciled.close()
    observed.close()
    with pytest.raises(CwError):
        former.view(_TICKET)


def test_proxy_cli_authorization(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cw.operator_continuity import Operator

    write_lane_client(_CLIENT, tmp_path)
    Operator.grant(_CLIENT, _TICKET, "y" * 48)
    args = [
        "operator-channel",
        "continuity",
        "--client-id",
        _CLIENT,
        "--ticket",
        _TICKET,
    ]
    runner = CliRunner()
    result = runner.invoke(main, args, env={"CW_OPERATOR_TOKEN": "x" * 48})
    assert result.exit_code != 0
    assert "Operator grant unavailable" in result.output
    started: list[str] = []

    def start(operator: Operator, *, adapter: str) -> None:
        assert "CW_OPERATOR_TOKEN" not in os.environ
        started.append(adapter)

    monkeypatch.setattr(proxy, "run_proxy", start)
    result = runner.invoke(main, args, env={"CW_OPERATOR_TOKEN": "y" * 48})
    assert result.exit_code == 0, result.output
    assert started == ["tools"]


def test_duplicate_enqueue_and_revocation_over_mcp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cw.dev_queue import load_dev_queue
    from cw.operator_continuity import Operator

    write_lane_client(_CLIENT, tmp_path)
    operator = Operator.grant(_CLIENT, _TICKET, "x" * 48)
    args = {
        "ticket": _TICKET,
        "revision": operator.view(_TICKET)["revision"],
        "action": "enqueue",
        "request_id": "submit",
    }

    async def action(client: ProxyClient, **changes: str) -> dict[str, Any]:
        result = await _rpc(
            client, "tools/call", name="ticket_action", arguments={**args, **changes}
        )
        return json.loads(result["content"][0]["text"])

    async def script(client: ProxyClient) -> None:
        await client.handshake()
        assert not (await action(client))["replayed"]
        assert (await action(client))["replayed"]
        assert (await action(client, request_id="new"))["error"] == "stale_revision"
        Operator.grant(_CLIENT, _TICKET, "y" * 48)
        assert (await action(client))["error"] == "unauthorized"
        await client.close_stdin()

    run_with_client(monkeypatch, lambda: proxy.run_proxy(operator), script)
    assert len(load_dev_queue().tasks) == 1
    write, read = anyio.create_memory_object_stream(1)
    with write, read:
        anyio.run(proxy._deliver, operator, write)
        assert not read.statistics().current_buffer_used


@pytest.mark.platform_sensitive
def test_requested_outcome_through_live_sse(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cw.cw_operator_events_channel import BASE_URL_ENV
    from cw.operator_continuity import Operator
    from tests._shared.channel_proxy import LocalSseServer

    write_lane_client(_CLIENT, tmp_path)
    task = TicketTask(**_SCOPE, status=QueueItemStatus.RUNNING)
    seed_queue([task])
    operator = Operator.grant(_CLIENT, _TICKET, "x" * 48)
    server = LocalSseServer()
    subscribed = anyio.Event()
    deliver = Operator.deliver

    def measured(self: Operator, callback: Any) -> None:
        deliver(self, callback)
        anyio.from_thread.run_sync(subscribed.set)

    monkeypatch.setattr(Operator, "deliver", measured)

    async def script(client: ProxyClient) -> None:
        await client.handshake()
        await subscribed.wait()
        task.status = QueueItemStatus.COMPLETED
        seed_queue([task])
        server.publish(
            {**_SCOPE, "event": "task.transition", "new_status": "completed"},
            notification_type="cw-operator-event",
            offset=1,
        )
        message = await client.next_message()
        assert json.loads(message.params["content"])["reason"] == "completed"
        await client.close_stdin()

    server.start()
    try:
        monkeypatch.setenv(BASE_URL_ENV, server.base_url)
        run_with_client(
            monkeypatch, lambda: proxy.run_proxy(operator, adapter="claude"), script
        )
    finally:
        server.stop()


async def _call_ticket(
    client: ProxyClient, ticket: str, **kwargs: str
) -> dict[str, Any]:
    """A simulated chat turn, driven only by an explicit request or interrupt."""
    result = await _rpc(
        client,
        "tools/call",
        name="ticket_action" if kwargs else "ticket_view",
        arguments={"ticket": ticket, **kwargs},
    )
    assert not result.get("isError")
    return json.loads(result["content"][0]["text"])


async def _replay_action(
    client: ProxyClient, ticket: str, action: str, revision: str, request_id: str
) -> None:
    for replayed in (False, True):
        response = await _call_ticket(
            client, ticket, action=action, revision=revision, request_id=request_id
        )
        assert response["replayed"] is replayed


def _complete_retry(tmp_path: Path, claim: tuple[str, str, str]) -> None:
    from cw.review_workspace import reconcile_workspace, record_document
    from tests.test_review_workspace import _document

    launch = reconcile_workspace(tmp_path, claim_retry=claim)
    assert launch.pending_roles == ("Performance",)
    assert launch.retry_brief
    assert "Performance" in launch.retry_brief
    with pytest.raises(CwError, match="claimed"):
        reconcile_workspace(tmp_path, claim_retry=claim)
    record_document(tmp_path, role="Performance", content=_document("Performance"))


def test_chat_link_to_mcp_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from cw.operator_continuity import Operator
    from tests import test_operator_continuity as chat
    from tests._clients_yaml import ClientSpec, write_clients_yaml

    link = "https://example.invalid/demo/issues/123"
    ticket = link.rsplit("/", 1)[-1]
    scope = (chat._CLIENT, chat._TICKET)
    write_clients_yaml(ClientSpec(chat._CLIENT, workspace_path=tmp_path))
    first = Operator.grant(*scope, chat._FIRST, review_recovery=True)

    async def enqueue(client: ProxyClient) -> None:
        await client.handshake()
        initial = await _call_ticket(client, ticket)
        await _replay_action(client, ticket, "enqueue", initial["revision"], "chat-1")
        await client.close_stdin()

    run_with_client(monkeypatch, lambda: proxy.run_proxy(first), enqueue)
    chat._five_roles(tmp_path)
    active = Operator.grant(*scope, chat._SECOND, review_recovery=True)
    send, stream = anyio.create_memory_object_stream(0)
    scripted_sse(monkeypatch, [Connect(stream)])
    attached = anyio.Event()
    deliver = Operator.deliver

    def measured(self: Operator, callback: Any) -> None:
        deliver(self, callback)
        anyio.from_thread.run_sync(attached.set)

    monkeypatch.setattr(Operator, "deliver", measured)

    async def recover(client: ProxyClient) -> None:
        await client.handshake()
        await attached.wait()
        assert not client.drain_nowait()
        chat._park_failure(tmp_path)
        await send.send(_event(client=chat._CLIENT, ticket_id=ticket))
        wakeup = await client.next_message()
        assert wakeup.method == "notifications/claude/channel"
        alert = json.loads(wakeup.params["content"])
        assert alert["reason"] == "reviewer_protocol_failure"
        view = await _call_ticket(client, ticket)
        assert view["revision"] == alert["revision"]
        assert len(view["review"]["completed_roles"]) == 5
        assert view["actions"] == ["retry_role"]
        await _replay_action(client, ticket, "retry_role", view["revision"], "chat-2")
        chat._dispatch_retry(tmp_path)
        _complete_retry(tmp_path, (*scope, "r1"))
        report = await _call_ticket(client, ticket)
        assert len(report["review"]["completed_roles"]) == 6
        assert report["review"]["protocol_retry_count"] == 1
        assert report["status"] == "running"
        assert not client.drain_nowait()
        await client.close_stdin()

    run_with_client(
        monkeypatch, lambda: proxy.run_proxy(active, adapter="claude"), recover
    )
    send.close()
    stream.close()
