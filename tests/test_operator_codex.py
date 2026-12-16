"""Exercise the actual WebSocket transport without starting Codex or a turn."""

from __future__ import annotations

import json
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from threading import Thread
from typing import TYPE_CHECKING, Any

import pytest
from websockets.sync.server import unix_serve

from cw.operator_codex import CodexDelivery

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from websockets.sync.server import ServerConnection


@contextmanager
def _server(
    status: str = "idle", target: str = "selected", outcome: str = "success"
) -> Iterator[tuple[CodexDelivery, list[dict[str, Any]]]]:
    requests: list[dict[str, Any]] = []

    def handle(ws: ServerConnection) -> None:
        for raw in ws:
            request = json.loads(raw)
            requests.append(request)
            match request["method"]:
                case "initialize":
                    result: dict[str, object] = {}
                case "initialized":
                    continue
                case "thread/read":
                    ws.send(
                        json.dumps({"method": "thread/status/changed", "params": {}})
                    )
                    result = {
                        "thread": {
                            "id": target,
                            "ephemeral": outcome == "ephemeral",
                            "status": {"type": status},
                        }
                    }
                case "thread/queue/add":
                    if outcome == "malformed":
                        ws.send(json.dumps({"id": "other", "result": {}}))
                        return
                    if outcome == "disconnect":
                        return
                    if outcome == "unsupported":
                        ws.send(
                            json.dumps({"id": request["id"], "error": {"code": -32601}})
                        )
                        return
                    client_id = request["params"]["clientUserMessageId"]
                    result = {
                        "queuedSubmission": {
                            "id": "submission",
                            "clientUserMessageId": client_id
                            if outcome == "success"
                            else "other",
                        }
                    }
                case _:
                    return
            ws.send(json.dumps({"id": request["id"], "result": result}))

    # Keep the UDS path short even on platforms with a long pytest basetemp.
    with (
        TemporaryDirectory() as directory,
        unix_serve(handle, f"{directory}/cw") as server,
    ):
        thread = Thread(target=server.serve_forever)
        thread.start()
        delivery = CodexDelivery(f"{directory}/cw", "selected")
        try:
            yield delivery, requests
        finally:
            delivery.close()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("status", ["active", "idle"])
def test_queues_without_steering_or_creating_a_thread(status: str) -> None:
    with _server(status) as (delivery, requests):
        delivery.send("attention")
    assert [request["method"] for request in requests] == [
        "initialize",
        "initialized",
        "thread/read",
        "thread/queue/add",
    ]
    assert requests[0]["params"]["capabilities"]["experimentalApi"] is True
    assert requests[2]["params"] == {"threadId": "selected"}
    params = requests[-1]["params"]
    assert params["threadId"] == "selected"
    assert params["clientUserMessageId"]
    assert params["input"] == [
        {"type": "text", "text": "attention", "text_elements": []}
    ]


@pytest.mark.parametrize(
    ("status", "target"),
    [("idle", "unrelated"), ("notLoaded", "selected"), ("systemError", "selected")],
)
def test_refuses_unavailable_target(status: str, target: str) -> None:
    with (
        _server(status, target) as (delivery, requests),
        pytest.raises(RuntimeError, match="loaded"),
    ):
        delivery.send("attention")
    assert requests[-1]["method"] == "thread/read"


@pytest.mark.parametrize(
    ("outcome", "reason"),
    [
        ("malformed", "Invalid"),
        ("disconnect", "unconfirmed"),
        ("unsupported", "rejected"),
        ("wrong", "acknowledge"),
    ],
)
def test_never_retries_or_falls_back_to_turn_start(outcome: str, reason: str) -> None:
    with (
        _server(outcome=outcome) as (delivery, requests),
        pytest.raises(RuntimeError, match=reason),
    ):
        delivery.send("attention")
    assert [request["method"] for request in requests[3:]] == ["thread/queue/add"]


def test_requires_local_socket_and_thread(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="absolute"):
        CodexDelivery("ws://localhost", "selected")
    with pytest.raises(RuntimeError, match="thread ID"):
        CodexDelivery(str(tmp_path), "")
    with pytest.raises(RuntimeError, match="Unix socket"):
        CodexDelivery(str(tmp_path), "selected").send("attention")


def test_rejects_ephemeral_thread_before_enqueue() -> None:
    with (
        _server(outcome="ephemeral") as (delivery, requests),
        pytest.raises(RuntimeError, match="persistent"),
    ):
        delivery.send("attention")
    assert requests[-1]["method"] == "thread/read"
