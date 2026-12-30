"""OpenCode v2 operator queue delivery contract."""

from __future__ import annotations

import base64
import json
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest

from cw.operator_opencode import OpenCodeDelivery

_SERVER = "http://127.0.0.1:4096"
_SESSION = "ses_example"
_ACK = {"sessionID": _SESSION, "delivery": "queue", "type": "user"}


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "fixture")
    client = MagicMock()
    client.getresponse.return_value.status = HTTPStatus.OK
    client.getresponse.return_value.read.return_value = json.dumps({"data": _ACK})
    return client


@pytest.mark.parametrize(
    ("host", "expected"),
    [("localhost", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("[::1]", "::1")],
)
def test_queue_only(connection: MagicMock, host: str, expected: str) -> None:
    with patch("http.client.HTTPConnection", return_value=connection) as ctor:
        delivery = OpenCodeDelivery(f"http://{host}:4096/", _SESSION)
        ctor.assert_called_once_with(expected, 4096, timeout=10)
        delivery.send("blocked #123 ☁")
        delivery.close()
    method, path, body, headers = connection.request.call_args.args
    assert (method, path) == ("POST", "/api/session/ses_example/prompt")
    assert json.loads(body) == {
        "text": "blocked #123 ☁",
        "delivery": "queue",
        "resume": True,
    }
    assert headers["Content-Type"] == "application/json"
    assert (
        headers["Authorization"]
        == "Basic " + base64.b64encode(b"opencode:fixture").decode()
    )


@pytest.mark.parametrize(
    "server",
    [
        "http://localhost:0",
        "http://127.0.0.1:65536",
        "http://open.example.org:4096",
        "http://127.0.0.1:4096/foo",
        "http://127.0.0.1:4096@elsewhere:4096",
        "http://user:password@127.0.0.1:4096",
    ],
)
def test_refuse_unsafe_target(server: str) -> None:
    with pytest.raises(RuntimeError, match="loopback"):
        OpenCodeDelivery(server, _SESSION)


def test_require_session_and_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    with pytest.raises(RuntimeError, match="session ID"):
        OpenCodeDelivery(_SERVER, "ses_1/../ses_2")
    with pytest.raises(RuntimeError, match="OPENCODE_SERVER_PASSWORD"):
        OpenCodeDelivery(_SERVER, _SESSION)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"{}",
        json.dumps({"data": {**_ACK, "sessionID": "ses_other"}}),
        json.dumps({"data": {**_ACK, "delivery": "steer"}}),
    ],
)
def test_fail_closed_on_bad_ack(connection: MagicMock, body: bytes | str) -> None:
    connection.getresponse.return_value.read.return_value = body
    with (
        patch("http.client.HTTPConnection", return_value=connection),
        pytest.raises(RuntimeError, match="OpenCode"),
    ):
        OpenCodeDelivery(_SERVER, _SESSION).send("blocked")
    connection.request.assert_called_once()
    connection.close.assert_called_once()


def test_no_redirect(connection: MagicMock) -> None:
    connection.getresponse.return_value.status = HTTPStatus.TEMPORARY_REDIRECT
    with (
        patch("http.client.HTTPConnection", return_value=connection),
        pytest.raises(RuntimeError, match="HTTP 307"),
    ):
        OpenCodeDelivery(_SERVER, _SESSION).send("blocked")
    connection.request.assert_called_once()
    connection.close.assert_called_once()


def test_ambiguous_timeout_is_not_retried(connection: MagicMock) -> None:
    connection.getresponse.side_effect = TimeoutError
    with (
        patch("http.client.HTTPConnection", return_value=connection),
        pytest.raises(RuntimeError, match="uncertain"),
    ):
        OpenCodeDelivery(_SERVER, _SESSION).send("blocked")
    connection.request.assert_called_once()
    connection.close.assert_called_once()
