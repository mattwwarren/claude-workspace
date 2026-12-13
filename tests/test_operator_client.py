"""Tests for ``cw.operator_client``: the HTTP client for the operator registry (#3979).

The client is driven over a real uvicorn server (``LiveAsgiServer``) serving either
the real ``build_subscription_routes`` app or a tiny stand-in app that misbehaves
in one specific way.
"""

from __future__ import annotations

import socket
from typing import TYPE_CHECKING, Any

import pytest

from cw.models.subscription import (
    Mark,
    MarkRequest,
    StatusView,
    SubscriptionRequest,
    SubscriptionView,
)
from cw.operator_client import RegistryClient, RegistryError
from cw.subscription_registry import SubscriptionRegistry
from tests._shared.channel_proxy import LiveAsgiServer
from tests._ticket_view_helpers import ACME, install_acme_client

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_CID = "a" * 32
_PATH = "/operator/subscriptions/{connection_id}"


@pytest.fixture(autouse=True)
def _acme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_acme_client(tmp_path, monkeypatch)


@pytest.fixture
def registry() -> SubscriptionRegistry:
    return SubscriptionRegistry()


@pytest.fixture
def server(registry: SubscriptionRegistry) -> Iterator[LiveAsgiServer]:
    pytest.importorskip(
        "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
    )
    from starlette.applications import Starlette

    from cw.operator_subscription_routes import build_subscription_routes

    app = Starlette(routes=build_subscription_routes(registry))
    with LiveAsgiServer(app) as live:
        yield live


@pytest.fixture
def client(registry: SubscriptionRegistry, server: LiveAsgiServer) -> RegistryClient:
    registry.connect(_CID)
    return RegistryClient(server.base_url, _CID)


def _serve_route(
    handler: Any, *, methods: list[str] | None = None, suffix: str = ""
) -> LiveAsgiServer:
    """A server whose only route is the scope path (+ *suffix*), run by *handler*."""
    from starlette.applications import Starlette
    from starlette.routing import Route

    route = Route(_PATH + suffix, handler, methods=methods or ["GET", "PUT"])
    return LiveAsgiServer(Starlette(routes=[route]))


def _error(client: RegistryClient, code: str) -> RegistryError:
    """Call ``put_scope`` and return the :class:`RegistryError` with *code*."""
    with pytest.raises(RegistryError) as raised:
        client.put_scope(SubscriptionRequest(client=ACME))
    assert raised.value.code == code
    return raised.value


class TestRoundTrips:
    def test_put_scope_returns_a_view(self, client: RegistryClient) -> None:
        view = client.put_scope(SubscriptionRequest(client=ACME, tickets=["#7"]))

        assert isinstance(view, SubscriptionView)
        assert view.connection_id == _CID[:8]
        assert (view.client, view.tickets) == (ACME, ["7"])

    def test_status_returns_a_status_view(self, client: RegistryClient) -> None:
        client.put_scope(SubscriptionRequest(client=ACME))

        view = client.status()

        assert isinstance(view, StatusView)
        assert view.subscription.client == ACME
        assert view.rows == []

    def test_mark_and_unmark_return_the_marks(self, client: RegistryClient) -> None:
        client.put_scope(SubscriptionRequest(client=ACME))

        marked = client.mark(MarkRequest(ticket="#7"))
        unmarked = client.unmark(MarkRequest(ticket="7"))

        assert [m.ticket for m in marked] == ["7"]
        assert all(isinstance(m, Mark) for m in marked)
        assert unmarked == []

    def test_a_base_url_path_prefix_is_honoured(
        self, registry: SubscriptionRegistry
    ) -> None:
        pytest.importorskip("starlette")
        from starlette.applications import Starlette
        from starlette.routing import Mount

        from cw.operator_subscription_routes import build_subscription_routes

        registry.connect(_CID)
        mount = Mount("/pfx", routes=build_subscription_routes(registry))
        with LiveAsgiServer(Starlette(routes=[mount])) as live:
            client = RegistryClient(f"{live.base_url}/pfx/", _CID)

            assert client.put_scope(SubscriptionRequest(client=ACME)).client == ACME


class TestServerErrors:
    def test_unknown_connection_is_409(self, server: LiveAsgiServer) -> None:
        client = RegistryClient(server.base_url, "f" * 32)

        error = _error(client, "unknown_connection")

        assert error.status == 409

    def test_unknown_client_is_422_with_the_server_detail(
        self, client: RegistryClient
    ) -> None:
        with pytest.raises(RegistryError) as raised:
            client.put_scope(SubscriptionRequest(client="no-such-client"))

        error = raised.value
        assert (error.code, error.status) == ("unknown_client", 422)
        assert error.detail
        assert error.detail != "unknown_client"

    def test_404_means_the_server_predates_the_routes(self) -> None:
        pytest.importorskip("starlette")
        from starlette.applications import Starlette

        with LiveAsgiServer(Starlette(routes=[])) as live:
            error = _error(RegistryClient(live.base_url, _CID), "server_unsupported")

        assert error.status == 404
        assert "cw queue-channel serve" in error.detail
        assert live.base_url in error.detail


class TestBadReplies:
    def test_a_non_json_body_is_bad_reply(self) -> None:
        pytest.importorskip("starlette")
        from starlette.responses import PlainTextResponse

        async def handler(_request: object) -> PlainTextResponse:
            return PlainTextResponse("nope")

        with _serve_route(handler) as live:
            _error(RegistryClient(live.base_url, _CID), "bad_reply")

    def test_an_error_status_without_an_error_code_is_bad_reply(self) -> None:
        pytest.importorskip("starlette")
        from starlette.responses import JSONResponse

        async def handler(_request: object) -> JSONResponse:
            return JSONResponse({"x": 1}, status_code=500)

        with _serve_route(handler) as live:
            error = _error(RegistryClient(live.base_url, _CID), "bad_reply")

        assert error.status == 500

    def test_a_malformed_success_body_is_bad_reply(self) -> None:
        pytest.importorskip("starlette")
        from starlette.responses import JSONResponse

        async def handler(_request: object) -> JSONResponse:
            return JSONResponse({"unexpected": 1})

        with _serve_route(handler) as live:
            _error(RegistryClient(live.base_url, _CID), "bad_reply")

    def test_a_malformed_marks_body_is_bad_reply(self) -> None:
        pytest.importorskip("starlette")
        from starlette.responses import JSONResponse

        async def handler(_request: object) -> JSONResponse:
            return JSONResponse({"marks": "not-a-list"})

        with _serve_route(handler, methods=["PUT"], suffix="/marks") as live:
            client = RegistryClient(live.base_url, _CID)
            with pytest.raises(RegistryError) as raised:
                client.mark(MarkRequest(ticket="7"))

        assert raised.value.code == "bad_reply"


class TestScheme:
    @pytest.mark.parametrize(
        ("scheme", "expected"),
        [("http", "HTTPConnection"), ("https", "HTTPSConnection")],
    )
    def test_the_connection_class_follows_the_url_scheme(
        self, monkeypatch: pytest.MonkeyPatch, scheme: str, expected: str
    ) -> None:
        opened: list[str] = []

        def _recorder(name: str) -> type:
            class _Refusing:
                def __init__(self, *_args: object, **_kwargs: object) -> None:
                    opened.append(name)

                def request(self, *_args: object, **_kwargs: object) -> None:
                    raise ConnectionRefusedError

                def close(self) -> None:
                    pass

            return _Refusing

        for name in ("HTTPConnection", "HTTPSConnection"):
            monkeypatch.setattr(f"http.client.{name}", _recorder(name))

        _error(RegistryClient(f"{scheme}://127.0.0.1:1", _CID), "server_unreachable")

        assert opened == [expected]


class TestUnreachable:
    def test_connection_refused_names_the_base_url(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base_url = f"http://127.0.0.1:{port}"

        error = _error(RegistryClient(base_url, _CID), "server_unreachable")

        assert base_url in error.detail
        assert error.status is None

    def test_a_slow_server_times_out_as_unreachable(self) -> None:
        pytest.importorskip("starlette")
        import anyio
        from starlette.responses import JSONResponse

        async def handler(_request: object) -> JSONResponse:
            await anyio.sleep(2)
            return JSONResponse({})

        with _serve_route(handler) as live:
            client = RegistryClient(live.base_url, _CID, timeout=0.2)

            _error(client, "server_unreachable")
