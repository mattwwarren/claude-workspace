"""Tests for cw.tick_snapshot -- idle client-wide dispatch.tick suppression (#4026)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from freezegun import freeze_time

from cw import tick_snapshot
from cw.atomic import atomic_write_text
from cw.config import clients_file, state_dir
from cw.events import read_events
from cw.exceptions import ConfigValidationError
from cw.models import DispatchSkipReason, OrchestratorEvent, OrchestratorEventType
from cw.sidecar_status import write_sidecar
from cw.tick_snapshot import (
    ClientTickRecord,
    ClientTickStore,
    is_idle_tick,
    read_client_ticks,
    record_client_tick,
    with_snapshot_ticks,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._dispatch_tick_helpers import client_tick_event, skip_tick_events
from tests._shared.default_paths import default_path

_T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
_SIDECAR = "dispatch_client_ticks.json"
_ACME = "acme"
_BETA = "beta"


@pytest.fixture(autouse=True)
def _fresh_unsynced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with an empty module-level unsynced set."""
    monkeypatch.setattr(tick_snapshot, "_unsynced", set())


def _idle(client: str = _ACME, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "client": client,
        "claimed": 0,
        "pending": 0,
        "running": 0,
        "cap": 2,
        "skip_reason": DispatchSkipReason.NO_PENDING,
        "freshness_detail": None,
        "lanes": {"default": {"running": 0, "max": 2}},
        "lane_occupants": {},
        "occupied": 0,
        "host_running": 0,
        "host_budget": 4,
    }
    payload.update(overrides)
    return payload


def _configure(*names: str) -> None:
    """Make *names* the clients in ``clients.yaml``."""
    write_clients_yaml(
        *(
            ClientSpec(name, workspace_path=default_path("ws-snapshot"))
            for name in names
        )
    )


def _snapshot_only(client: str, at: datetime, **overrides: object) -> None:
    """Seed *client*'s snapshot with no inbox event, as after an inbox prune."""
    payload = dict(_idle(client, **overrides))
    payload["skip_reason"] = "no_pending"
    store = read_client_ticks()
    store.clients[client] = ClientTickRecord(seen_at=at, payload=payload)
    write_sidecar(_SIDECAR, store, logging.getLogger(__name__))


def _ticks() -> list[OrchestratorEvent]:
    return read_events(event_types=[OrchestratorEventType.DISPATCH_TICK])


def _record_at(at: datetime, payload: dict[str, object]) -> bool:
    with freeze_time(at):
        return record_client_tick(payload)


class TestIsIdleTick:
    def test_idle_payload_is_idle(self) -> None:
        assert is_idle_tick(_idle()) is True

    @pytest.mark.parametrize(
        "field", ["claimed", "pending", "running", "occupied"], ids=str
    )
    def test_any_nonzero_count_is_not_idle(self, field: str) -> None:
        assert is_idle_tick(_idle(**{field: 1})) is False

    def test_last_error_present_is_not_idle(self) -> None:
        assert is_idle_tick(_idle(last_error="")) is False

    def test_gate_skip_reason_is_not_idle(self) -> None:
        payload = _idle(skip_reason=DispatchSkipReason.FRESHNESS_GATE)
        assert is_idle_tick(payload) is False

    def test_plain_string_skip_reason_counts(self) -> None:
        assert is_idle_tick(_idle(skip_reason="no_pending")) is True

    def test_missing_count_is_not_idle(self) -> None:
        payload = _idle()
        del payload["occupied"]
        assert is_idle_tick(payload) is False


class TestRecordClientTick:
    def test_first_call_logs_and_writes_sidecar(self, tmp_config_dir: Path) -> None:
        assert _record_at(_T0, _idle()) is True

        assert len(_ticks()) == 1
        store = read_client_ticks()
        assert store.clients[_ACME].seen_at == _T0
        assert store.clients[_ACME].payload["skip_reason"] == "no_pending"

    def test_identical_idle_repeat_is_suppressed(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle())

        assert _record_at(_T0 + timedelta(seconds=30), _idle()) is False

        assert len(_ticks()) == 1
        assert read_client_ticks().clients[_ACME].seen_at == _T0 + timedelta(seconds=30)

    def test_changed_idle_payload_logs(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle())

        assert _record_at(_T0 + timedelta(seconds=30), _idle(cap=3)) is True

        assert len(_ticks()) == 2

    def test_non_idle_identical_repeat_still_logs(self, tmp_config_dir: Path) -> None:
        busy = _idle(pending=1)
        _record_at(_T0, busy)

        assert _record_at(_T0 + timedelta(seconds=30), busy) is True

        assert len(_ticks()) == 2

    def test_missing_sidecar_fails_open(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle())
        (state_dir() / _SIDECAR).unlink()

        assert _record_at(_T0 + timedelta(seconds=30), _idle()) is True

        assert len(_ticks()) == 2

    def test_corrupt_sidecar_fails_open(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle())
        (state_dir() / _SIDECAR).write_text("{not json")

        assert _record_at(_T0 + timedelta(seconds=30), _idle()) is True

        assert len(_ticks()) == 2
        assert _ACME in read_client_ticks().clients

    def test_sidecar_write_oserror_is_swallowed(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.tick_snapshot.atomic_write_text", _boom)

        with caplog.at_level("WARNING"):
            assert _record_at(_T0, _idle()) is True

        assert len(_ticks()) == 1
        assert read_client_ticks() == ClientTickStore()
        assert any(_SIDECAR in r.getMessage() for r in caplog.records)

    def test_unwritable_sidecar_logs_the_idle_repeat(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A suppressed tick needs a durable snapshot; without one, log it."""
        _record_at(_T0, _idle())

        def _boom(*_a: object, **_k: object) -> None:
            msg = "state dir unwritable"
            raise OSError(msg)

        monkeypatch.setattr("cw.tick_snapshot.atomic_write_text", _boom)

        with caplog.at_level("WARNING"):
            assert _record_at(_T0 + timedelta(seconds=30), _idle()) is True

        assert len(_ticks()) == 2
        assert _ticks()[-1].created_at == _T0 + timedelta(seconds=30)
        assert read_client_ticks().clients[_ACME].seen_at == _T0
        assert any(_SIDECAR in r.getMessage() for r in caplog.records)

    def test_transient_write_failure_logs_tick_and_refreshes_snapshot(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _record_at(_T0, _idle())
        real_write = atomic_write_text
        calls: list[int] = []

        def _fail_once(path: Path, text: str) -> None:
            calls.append(1)
            if len(calls) == 1:
                msg = "transient"
                raise OSError(msg)
            real_write(path, text)

        monkeypatch.setattr("cw.tick_snapshot.atomic_write_text", _fail_once)
        later = _T0 + timedelta(seconds=30)

        assert _record_at(later, _idle()) is True

        assert len(_ticks()) == 2
        assert read_client_ticks().clients[_ACME].seen_at == later
        # The retried snapshot is written, so the next idle repeat suppresses.
        assert _record_at(later + timedelta(seconds=30), _idle()) is False
        assert len(_ticks()) == 2

    def test_lost_write_after_logged_tick_does_not_suppress_next_idle(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A write lost after a logged tick must not let a stale payload suppress."""
        _record_at(_T0, _idle())  # X: logged, written
        real_write = atomic_write_text
        broken = {"on": True}

        def _flaky(path: Path, text: str) -> None:
            if broken["on"]:
                msg = "transient"
                raise OSError(msg)
            real_write(path, text)

        monkeypatch.setattr("cw.tick_snapshot.atomic_write_text", _flaky)
        # Y: appended, but its snapshot write is lost; stored payload stays X.
        assert _record_at(_T0 + timedelta(seconds=30), _idle(cap=3)) is True
        assert len(_ticks()) == 2
        broken["on"] = False

        # Idle X again: the log ends at Y, so it must be appended, not suppressed.
        assert _record_at(_T0 + timedelta(seconds=60), _idle()) is True
        assert len(_ticks()) == 3
        assert _ticks()[-1].payload["cap"] == 2

        # Back in sync: the next identical idle tick suppresses again.
        assert _record_at(_T0 + timedelta(seconds=90), _idle()) is False
        assert len(_ticks()) == 3

    def test_sequence_with_working_writes_appends_changes_and_suppresses_repeat(
        self, tmp_config_dir: Path
    ) -> None:
        assert _record_at(_T0, _idle()) is True
        assert _record_at(_T0 + timedelta(seconds=30), _idle(cap=3)) is True
        assert _record_at(_T0 + timedelta(seconds=60), _idle()) is True
        assert len(_ticks()) == 3

        assert _record_at(_T0 + timedelta(seconds=90), _idle()) is False
        assert len(_ticks()) == 3

    def test_record_event_failure_leaves_sidecar_unchanged(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _record_at(_T0, _idle())
        before = read_client_ticks()

        def _boom(*_a: object, **_k: object) -> None:
            msg = "inbox unwritable"
            raise OSError(msg)

        monkeypatch.setattr("cw.tick_snapshot.record_event", _boom)

        with pytest.raises(OSError, match="inbox unwritable"):
            _record_at(_T0 + timedelta(seconds=30), _idle(pending=1))

        assert read_client_ticks() == before

    def test_two_clients_are_independent(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle(_ACME))

        assert _record_at(_T0 + timedelta(seconds=1), _idle(_BETA)) is True
        assert _record_at(_T0 + timedelta(seconds=30), _idle(_ACME)) is False
        assert _record_at(_T0 + timedelta(seconds=31), _idle(_BETA)) is False

        assert len(_ticks()) == 2
        assert set(read_client_ticks().clients) == {_ACME, _BETA}

    def test_strenum_payload_equals_round_tripped_sidecar(
        self, tmp_config_dir: Path
    ) -> None:
        _record_at(_T0, _idle(skip_reason=DispatchSkipReason.NO_PENDING))

        suppressed = _record_at(
            _T0 + timedelta(seconds=30), _idle(skip_reason="no_pending")
        )

        assert suppressed is False

    def test_logged_tick_seen_at_matches_event_time(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle())

        assert read_client_ticks().clients[_ACME].seen_at == _ticks()[0].created_at

    def test_payload_without_client_logs_and_skips_sidecar(
        self, tmp_config_dir: Path
    ) -> None:
        payload = _idle()
        del payload["client"]

        assert _record_at(_T0, payload) is True
        assert _record_at(_T0 + timedelta(seconds=30), payload) is True

        assert len(_ticks()) == 2
        assert read_client_ticks() == ClientTickStore()


class TestWithSnapshotTicks:
    def test_empty_sidecar_returns_input_unchanged(self, tmp_config_dir: Path) -> None:
        events = [client_tick_event(_ACME, _T0)]

        assert with_snapshot_ticks(events) == events

    def test_newer_snapshot_adds_synthetic_tick(self, tmp_config_dir: Path) -> None:
        _configure(_ACME)
        _record_at(_T0, _idle())
        _record_at(_T0 + timedelta(minutes=20), _idle())
        logged = _ticks()

        merged = with_snapshot_ticks(logged)

        assert len(merged) == 2
        synthetic = merged[-1]
        assert synthetic.type is OrchestratorEventType.DISPATCH_TICK
        assert synthetic.created_at == _T0 + timedelta(minutes=20)
        assert synthetic.payload["client"] == _ACME
        assert len(_ticks()) == 1

    def test_log_newer_than_snapshot_wins(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle())
        newer = client_tick_event(_ACME, _T0 + timedelta(minutes=5))

        assert with_snapshot_ticks([newer]) == [newer]

    def test_equal_times_add_nothing(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle())
        logged = _ticks()

        assert with_snapshot_ticks(logged) == logged

    def test_snapshot_supplies_client_absent_from_log(
        self, tmp_config_dir: Path
    ) -> None:
        _configure(_ACME, _BETA)
        _record_at(_T0, _idle(_BETA))
        other = client_tick_event(_ACME, _T0 - timedelta(minutes=1))

        merged = with_snapshot_ticks([other])

        assert [e.payload["client"] for e in merged] == [_ACME, _BETA]

    def test_per_ticket_tick_is_not_the_client_tick(self, tmp_config_dir: Path) -> None:
        _configure(_ACME)
        _record_at(_T0, _idle())
        per_ticket = skip_tick_events(
            _ACME,
            "T-1",
            "worktree_occupied",
            count=1,
            start=_T0 + timedelta(minutes=1),
        )

        merged = with_snapshot_ticks(per_ticket)

        assert len(merged) == 2
        assert "ticket_id" not in merged[-1].payload

    def test_other_event_types_do_not_count_as_ticks(
        self, tmp_config_dir: Path
    ) -> None:
        _configure(_ACME)
        _record_at(_T0, _idle())
        newer_other = OrchestratorEvent(
            type=OrchestratorEventType.PR_REGISTERED,
            payload={"client": _ACME},
            created_at=_T0 + timedelta(minutes=5),
        )
        older_tick = client_tick_event(_ACME, _T0 - timedelta(minutes=5))

        merged = with_snapshot_ticks([older_tick, newer_other])

        assert len(merged) == 3
        assert merged[-1].created_at == _T0

    def test_newest_log_tick_wins_regardless_of_order(
        self, tmp_config_dir: Path
    ) -> None:
        _record_at(_T0, _idle())
        newer = client_tick_event(_ACME, _T0 + timedelta(minutes=5))
        older = client_tick_event(_ACME, _T0 - timedelta(minutes=5))

        assert with_snapshot_ticks([newer, older]) == [newer, older]

    def test_tick_without_string_client_is_ignored(self, tmp_config_dir: Path) -> None:
        _configure(_ACME)
        _record_at(_T0, _idle())
        clientless = OrchestratorEvent(
            type=OrchestratorEventType.DISPATCH_TICK,
            payload={"client": 7},
            created_at=_T0 + timedelta(minutes=5),
        )

        merged = with_snapshot_ticks([clientless])

        assert len(merged) == 2


class TestConfiguredClientFilter:
    def test_unconfigured_client_is_not_overlaid(self, tmp_config_dir: Path) -> None:
        _configure(_ACME)
        _snapshot_only(_ACME, _T0, pending=1)
        _snapshot_only(_BETA, _T0, pending=1)

        merged = with_snapshot_ticks([])

        assert [e.payload["client"] for e in merged] == [_ACME]

    def test_no_clients_configured_overlays_nothing(self, tmp_config_dir: Path) -> None:
        _snapshot_only(_ACME, _T0, pending=1)

        assert with_snapshot_ticks([]) == []

    def test_logged_tick_of_unconfigured_client_is_kept(
        self, tmp_config_dir: Path
    ) -> None:
        _configure(_ACME)
        gone = client_tick_event(_BETA, _T0)

        assert with_snapshot_ticks([gone]) == [gone]

    def test_unconfigured_client_is_absent_from_the_stale_tick_map(
        self, tmp_config_dir: Path
    ) -> None:
        from cw.orchestrate import latest_tick_summary_by_client

        _configure(_ACME)
        _snapshot_only(_ACME, _T0, pending=1)
        _snapshot_only(_BETA, _T0, pending=1)

        assert set(latest_tick_summary_by_client()) == {_ACME}

    @pytest.mark.parametrize(
        "exc",
        [ConfigValidationError("bad"), OSError("io"), ValueError("v")],
        ids=["cwerror", "oserror", "valueerror"],
    )
    def test_config_load_failure_fails_open(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        exc: Exception,
    ) -> None:
        _snapshot_only(_BETA, _T0, pending=1)

        def _boom() -> None:
            raise exc

        monkeypatch.setattr("cw.tick_snapshot.load_clients", _boom)

        merged = with_snapshot_ticks([])

        assert [e.payload["client"] for e in merged] == [_BETA]

    def test_unparseable_clients_yaml_fails_open(self, tmp_config_dir: Path) -> None:
        _snapshot_only(_BETA, _T0, pending=1)
        _configure(_ACME)
        clients_file().write_text("clients: [unclosed")

        merged = with_snapshot_ticks([])

        assert [e.payload["client"] for e in merged] == [_BETA]


class TestPayloadNormalisation:
    def test_tuple_value_equals_its_json_list_form(self, tmp_config_dir: Path) -> None:
        _record_at(_T0, _idle(lanes={"default": (0, 2)}))

        suppressed = _record_at(
            _T0 + timedelta(seconds=30), _idle(lanes={"default": (0, 2)})
        )

        assert suppressed is False
