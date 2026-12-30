"""Tests for ``cw.operator_subscription_routes``: the cw-operator HTTP routes (#3979).

The routes are driven through a bare Starlette app over a real
``SubscriptionRegistry``; connections are created with ``registry.connect`` so
no SSE stream is involved.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

from cw.config import (
    clients_file,
    dev_queue_file,
    orchestrator_config_file,
    state_file,
)
from cw.dev_queue import load_dev_queue
from cw.models import DEFAULT_LANE, QueueItemStatus
from cw.subscription_matching import shape_record
from cw.subscription_registry import SubscriptionRegistry
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    bound_session_for,
    install_acme_client,
    make_blocked,
    make_task,
    seed_queue,
    write_stuck_lane,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from starlette.testclient import TestClient

_FAST = "fast"
_A = "a" * 32
_B = "b" * 32
_UNKNOWN = "f" * 32
_FULL_IDS = (_A, _B, _UNKNOWN)


@pytest.fixture(autouse=True)
def _acme(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_acme_client(tmp_path, monkeypatch, lanes=(DEFAULT_LANE, _FAST))


@pytest.fixture
def registry() -> SubscriptionRegistry:
    return SubscriptionRegistry()


@pytest.fixture
def http(registry: SubscriptionRegistry) -> Iterator[TestClient]:
    pytest.importorskip(
        "starlette", reason="requires mcp extras: pip install 'cw[mcp]'"
    )
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from cw.operator_subscription_routes import build_subscription_routes

    app = Starlette(routes=build_subscription_routes(registry))
    with TestClient(app) as client:
        yield client


def _sub(connection_id: str) -> str:
    return f"/operator/subscriptions/{connection_id}"


def _marks(connection_id: str) -> str:
    return f"{_sub(connection_id)}/marks"


def _put_scope(
    http: TestClient,
    connection_id: str,
    client: str | None = ACME,
    **extra: object,
) -> Any:
    return http.put(_sub(connection_id), json={"client": client, **extra})


def _assert_error(response: Any, status: int, code: str) -> None:
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error", "detail"}
    assert body["error"] == code
    assert isinstance(body["detail"], str)


def _assert_no_full_ids(response: Any) -> None:
    for full in _FULL_IDS:
        assert full not in response.text


class TestPutScope:
    def test_accepted_scope_returns_the_view(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)

        response = _put_scope(
            http, _A, lanes=[DEFAULT_LANE, _FAST], tickets=["#7", "ACM-9"]
        )

        assert response.status_code == 200
        body = response.json()
        assert body["connection_id"] == _A[:8]
        assert len(body["connection_id"]) == 8
        assert body["client"] == ACME
        assert body["lanes"] == [DEFAULT_LANE, _FAST]
        assert body["tickets"] == ["7", "ACM-9"]
        assert body["marks"] == []
        _assert_no_full_ids(response)

    def test_whole_client_scope_has_empty_narrowing(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)

        body = _put_scope(http, _A).json()

        assert body["lanes"] == []
        assert body["tickets"] == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"content": b"not json"},
            {"json": {"client": ACME, "surprise": 1}},
            {"json": {"client": None, "lanes": [_FAST]}},
            {"json": {"client": ACME, "tickets": ["#"]}},
        ],
        ids=["non_json", "extra_key", "lanes_without_client", "blank_ticket"],
    )
    def test_invalid_body_is_400(
        self,
        registry: SubscriptionRegistry,
        http: TestClient,
        kwargs: dict[str, Any],
    ) -> None:
        registry.connect(_A)

        response = http.put(_sub(_A), **kwargs)

        _assert_error(response, 400, "invalid_request")

    def test_unknown_connection_is_409(self, http: TestClient) -> None:
        response = _put_scope(http, _UNKNOWN)

        _assert_error(response, 409, "unknown_connection")
        _assert_no_full_ids(response)

    def test_unknown_client_is_422(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)

        response = _put_scope(http, _A, client="nobody")

        _assert_error(response, 422, "unknown_client")

    def test_unknown_lane_is_422(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)

        response = _put_scope(http, _A, lanes=["nope"])

        _assert_error(response, 422, "unknown_lane")
        assert "nope" in response.json()["detail"]

    def test_malformed_clients_yaml_is_503(
        self,
        registry: SubscriptionRegistry,
        http: TestClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        registry.connect(_A)
        clients_file().write_text("acme: [unclosed")

        with caplog.at_level(logging.WARNING):
            response = _put_scope(http, _A)

        _assert_error(response, 503, "config_unavailable")
        assert any(
            r.levelno == logging.WARNING and "config_unavailable" in r.getMessage()
            for r in caplog.records
        )

    def test_null_client_is_accepted_without_reading_clients_yaml(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)
        clients_file().write_text("acme: [unclosed")

        response = _put_scope(http, _A, client=None)

        assert response.status_code == 200
        assert response.json()["client"] is None

    @pytest.mark.parametrize(
        ("rejected", "status", "code"),
        [
            ({"client": "nobody"}, 422, "unknown_client"),
            ({"client": ACME, "lanes": ["nope"]}, 422, "unknown_lane"),
        ],
        ids=["unknown_client", "unknown_lane"],
    )
    def test_rejected_put_keeps_the_previous_scope_and_registers(
        self,
        registry: SubscriptionRegistry,
        http: TestClient,
        rejected: dict[str, Any],
        status: int,
        code: str,
    ) -> None:
        registry.connect(_A)
        assert _put_scope(http, _A, tickets=["5"]).status_code == 200
        registry.connect(_B)
        assert (entry := registry.get(_B)) is not None
        assert entry.registered is False

        _assert_error(http.put(_sub(_B), json=rejected), status, code)
        _assert_error(http.put(_sub(_A), json=rejected), status, code)

        kept = registry.get(_A)
        assert kept is not None
        assert kept.client == ACME
        assert kept.tickets == frozenset({"5"})
        held = registry.get(_B)
        assert held is not None
        assert held.registered is True
        assert held.client is None
        assert http.get(_sub(_A)).json()["subscription"]["client"] == ACME

    def test_invalid_body_also_marks_the_entry_registered(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)

        _assert_error(http.put(_sub(_A), content=b"{"), 400, "invalid_request")

        entry = registry.get(_A)
        assert entry is not None
        assert entry.registered is True


class TestGetStatus:
    def test_before_first_registration_is_409(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)

        _assert_error(http.get(_sub(_A)), 409, "unknown_connection")

    def test_unknown_id_is_409(self, http: TestClient) -> None:
        _assert_error(http.get(_sub(_UNKNOWN)), 409, "unknown_connection")

    def test_status_lists_rows_and_peers(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        seed_queue([make_blocked(stage="impl", disposition="some_future_park")])
        registry.connect(_A)
        registry.connect(_B)
        assert _put_scope(http, _A).status_code == 200
        assert _put_scope(http, _B, tickets=[ACME_TICKET]).status_code == 200

        response = http.get(_sub(_A))

        assert response.status_code == 200
        body = response.json()
        assert body["subscription"]["connection_id"] == _A[:8]
        (row,) = body["rows"]
        assert row["ticket_id"] == ACME_TICKET
        assert row["client"] == ACME
        assert row["state"] == "parked"
        assert row["status"] == QueueItemStatus.BLOCKED_ON_USER.value
        assert [peer["connection_id"] for peer in body["peers"]] == [_B[:8]]
        _assert_no_full_ids(response)

    def test_unreadable_queue_is_503(
        self,
        registry: SubscriptionRegistry,
        http: TestClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        registry.connect(_A)
        assert _put_scope(http, _A).status_code == 200

        def _boom() -> None:
            msg = "disk gone"
            raise OSError(msg)

        monkeypatch.setattr("cw.operator_subscription_routes.load_dev_queue", _boom)

        _assert_error(http.get(_sub(_A)), 503, "state_unavailable")

    @pytest.mark.parametrize(
        ("config_file", "broken_line"),
        [
            pytest.param(clients_file, "  broken: 5\n", id="clients-yaml"),
            pytest.param(
                orchestrator_config_file,
                "attention_digest_window_start_hour: nope\n",
                id="orchestrator-yaml",
            ),
        ],
    )
    def test_invalid_config_is_503_not_missing_stuck_rows(
        self,
        registry: SubscriptionRegistry,
        http: TestClient,
        config_file: Callable[[], Path],
        broken_line: str,
    ) -> None:
        seed_queue([make_task(status=QueueItemStatus.PENDING, lane=DEFAULT_LANE)])
        write_stuck_lane()
        registry.connect(_A)
        assert _put_scope(http, _A).status_code == 200
        (row,) = http.get(_sub(_A)).json()["rows"]
        assert row["state"] == "stuck"

        path = config_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = path.read_text() if path.exists() else ""
        path.write_text(previous + broken_line)

        _assert_error(http.get(_sub(_A)), 503, "state_unavailable")


class TestMarks:
    def _subscribed(self, registry: SubscriptionRegistry, http: TestClient) -> None:
        registry.connect(_A)
        assert _put_scope(http, _A).status_code == 200

    def test_add_ticket_mark_canonicalises(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        self._subscribed(registry, http)

        response = http.put(_marks(_A), json={"ticket": " #7 "})

        assert response.status_code == 200
        (mark,) = response.json()["marks"]
        assert mark["ticket"] == "7"
        assert mark["pr"] is None
        assert mark["client"] == ACME

    def test_adding_twice_is_idempotent(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        self._subscribed(registry, http)

        http.put(_marks(_A), json={"ticket": "7"})
        response = http.put(_marks(_A), json={"ticket": "#7"})

        assert response.status_code == 200
        assert len(response.json()["marks"]) == 1

    def test_pr_mark_and_delete(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        self._subscribed(registry, http)
        added = http.put(_marks(_A), json={"pr": 42})
        assert [m["pr"] for m in added.json()["marks"]] == [42]
        http.put(_marks(_A), json={"ticket": "7"})

        removed = http.request("DELETE", _marks(_A), json={"pr": 42})

        assert removed.status_code == 200
        assert [m["ticket"] for m in removed.json()["marks"]] == ["7"]

    def test_delete_of_a_mark_not_held_is_200(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        self._subscribed(registry, http)

        response = http.request("DELETE", _marks(_A), json={"ticket": "#99"})

        assert response.status_code == 200
        assert response.json() == {"marks": []}

    @pytest.mark.parametrize(
        "body",
        [
            {"ticket": "7", "pr": 1},
            {},
            {"pr": 0},
            {"pr": True},
            {"ticket": "#"},
        ],
        ids=["both", "neither", "pr_zero", "pr_bool", "blank_ticket"],
    )
    @pytest.mark.parametrize("method", ["PUT", "DELETE"])
    def test_invalid_mark_body_is_400(
        self,
        registry: SubscriptionRegistry,
        http: TestClient,
        method: str,
        body: dict[str, Any],
    ) -> None:
        self._subscribed(registry, http)

        _assert_error(
            http.request(method, _marks(_A), json=body), 400, "invalid_request"
        )

    def test_unknown_connection_is_409(self, http: TestClient) -> None:
        response = http.put(_marks(_UNKNOWN), json={"ticket": "7"})

        _assert_error(response, 409, "unknown_connection")
        _assert_no_full_ids(response)

    def test_subscribed_to_nothing_is_422_no_scope(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)
        assert _put_scope(http, _A, client=None).status_code == 200

        response = http.put(_marks(_A), json={"ticket": "7"})

        _assert_error(response, 422, "no_scope")


class TestPresence:
    def _query(self, http: TestClient, query: str) -> Any:
        return http.get(f"/operator/presence?{query}")

    @pytest.mark.parametrize(
        "query",
        [
            "lane=default&ticket=1",
            "client=acme&ticket=1",
            "client=acme&lane=default",
            "client=%20&lane=default&ticket=1",
            "client=acme&lane=&ticket=1",
            "client=acme&lane=default&ticket=%20",
            "client=acme&lane=default&ticket=%23",
        ],
        ids=[
            "no_client",
            "no_lane",
            "no_ticket",
            "blank_client",
            "empty_lane",
            "blank_ticket",
            "hash_only_ticket",
        ],
    )
    def test_missing_or_blank_params_are_400(
        self, http: TestClient, query: str
    ) -> None:
        _assert_error(self._query(http, query), 400, "invalid_request")

    def test_present_then_absent_after_disconnect(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        token = registry.connect(_A)
        assert _put_scope(http, _A).status_code == 200
        query = f"client={ACME}&lane={DEFAULT_LANE}&ticket={ACME_TICKET}"

        assert self._query(http, query).json() == {"present": True}

        registry.disconnect(_A, token)

        assert self._query(http, query).json() == {"present": False}

    def test_unknown_client_is_not_present(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)
        assert _put_scope(http, _A).status_code == 200

        response = self._query(http, f"client=nobody&lane={DEFAULT_LANE}&ticket=1")

        assert response.json() == {"present": False}

    def test_hash_prefixed_ticket_matches_a_tickets_only_scope(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        registry.connect(_A)
        assert _put_scope(http, _A, tickets=["1"]).status_code == 200

        hit = self._query(http, f"client={ACME}&lane={DEFAULT_LANE}&ticket=%231")
        miss = self._query(http, f"client={ACME}&lane={DEFAULT_LANE}&ticket=%232")

        assert hit.json() == {"present": True}
        assert miss.json() == {"present": False}


class TestNoFullIdsInResponses:
    def test_every_route_shows_only_8_char_ids(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        seed_queue([make_blocked(disposition="some_future_park")])
        registry.connect(_A)
        registry.connect(_B)
        responses = [
            _put_scope(http, _A),
            _put_scope(http, _B),
            http.get(_sub(_A)),
            http.put(_marks(_A), json={"ticket": ACME_TICKET}),
            http.get(_sub(_B)),
            http.request("DELETE", _marks(_A), json={"ticket": ACME_TICKET}),
            http.get(f"/operator/presence?client={ACME}&lane=default&ticket=1"),
            http.get(_sub(_UNKNOWN)),
            http.put(_marks(_UNKNOWN), json={"ticket": "1"}),
        ]

        for response in responses:
            _assert_no_full_ids(response)


def _bytes_of(path: Path) -> bytes | None:
    return path.read_bytes() if path.exists() else None


class TestReadOnlyWithRespectToTheQueue:
    def test_no_route_or_push_shaping_writes_the_dev_queue(
        self, registry: SubscriptionRegistry, http: TestClient
    ) -> None:
        task = make_blocked(disposition="some_future_park")
        pending = make_task(ticket_id="ACM-2", status=QueueItemStatus.PENDING)
        seed_queue([task, pending], [bound_session_for(task)])
        queue_before = _bytes_of(dev_queue_file())
        state_before = _bytes_of(state_file())
        assert queue_before is not None
        assert state_before is not None

        registry.connect(_A)
        registry.connect(_B)
        assert _put_scope(http, _A).status_code == 200
        assert _put_scope(http, _B, lanes=[_FAST]).status_code == 200
        assert http.get(_sub(_A)).status_code == 200
        assert http.put(_marks(_A), json={"ticket": ACME_TICKET}).status_code == 200
        assert (
            http.request("DELETE", _marks(_A), json={"ticket": ACME_TICKET}).status_code
            == 200
        )
        assert http.get(
            f"/operator/presence?client={ACME}&lane={DEFAULT_LANE}&ticket=1"
        ).json() == {"present": True}
        envelope = {
            "notification_type": "cw-operator-event",
            "message": json.dumps(
                {
                    "event": "task.transition",
                    "client": ACME,
                    "ticket_id": ACME_TICKET,
                }
            ),
            "title": "t",
        }
        connection = registry.get(_A)
        assert connection is not None
        shape_record(envelope, connection, registry.snapshot(), load_dev_queue())

        assert _bytes_of(dev_queue_file()) == queue_before
        assert _bytes_of(state_file()) == state_before
