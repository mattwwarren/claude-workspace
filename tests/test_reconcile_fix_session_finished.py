"""Tests for the finished fix-session completion sweep (#4034).

The roster entry comes from ``tests/fixtures/claude_agents_finished_job.json``
via :func:`tests._shared.roster_entries.agent_entry`. Provenance: no live
``state: "done"`` entry existed on the implementing machine's
``claude agents --json``, so the fixture is built strictly from R1's nine keys
(the operator's real capture: ``state: "done"``, ``status: "busy"``), with
``kind``/``name``/``startedAt`` value shapes copied from the waiting fixture.
The sweep keys on ``state == "done"`` only; ``status`` is never read.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel, ValidationError

from cw.events import read_events
from cw.models import (
    CompletionReason,
    CwState,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    Session,
    SessionPurpose,
    SessionStatus,
    TicketTask,
)
from cw.reconcile import evidenced_completion
from cw.reconcile import fix_session_finished as ffs
from cw.reconcile.deferred import DeferredReconcileJobs, is_surface_stop_queued
from cw.reconcile.dirty_checks import normalize_roster
from tests._reconcile_helpers import _stamp_transcript_age, _write_agent_spawn_stamp
from tests._shared.roster_entries import FINISHED_JOB_FIXTURE, agent_entry
from tests._shared.session_seeding import _make_daemon_session, _make_ticket_task

if TYPE_CHECKING:
    from collections.abc import Callable

_SHORT = "abcdef12"
_NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
_CONFIG = OrchestratorConfig()
_SETTLE = _CONFIG.sentinel_unrouted_check_seconds


def _fix_session(tmp_path: Path, **overrides: object) -> Session:
    values: dict[str, object] = {
        "id": "fix-sess",
        "name": "client-a/fix-T-1",
        "client": "client-a",
        "purpose": SessionPurpose.FIX,
        "status": SessionStatus.ACTIVE,
        "surface_ref": _SHORT,
        "worktree_path": tmp_path / "wt",
        "started_at": _NOW - timedelta(hours=1),
    }
    values.update(overrides)
    return _make_daemon_session(**values)


def _row(**overrides: object) -> TicketTask:
    values: dict[str, object] = {
        "ticket_id": "T-1",
        "client": "client-a",
        "status": QueueItemStatus.RUNNING,
        "session_id": "review-sess",
        "fix_dispatch_session_id": "fix-sess",
    }
    values.update(overrides)
    return _make_ticket_task(**values)


def _stamp(tmp_path: Path, *, minutes: float = 10) -> None:
    _stamp_transcript_age(
        Path.home(),
        tmp_path / "wt",
        stale_minutes=minutes,
        now=_NOW,
        surface_ref=_SHORT,
    )


def _sweep(
    state: CwState,
    *,
    agents: list[dict[str, object]] | None = None,
    tasks: list[TicketTask] | None = None,
    deferred: DeferredReconcileJobs | None = None,
    roster_captured_at: datetime | None = None,
) -> list[str]:
    roster = [agent_entry()] if agents is None else agents
    _live, surface_to_full = normalize_roster(roster)
    return ffs.sweep_finished_fix_sessions(
        state,
        agents=roster,
        surface_to_full=surface_to_full,
        tasks=[_row()] if tasks is None else tasks,
        now=_NOW,
        config=_CONFIG,
        deferred=DeferredReconcileJobs() if deferred is None else deferred,
        roster_captured_at=roster_captured_at,
    )


class _Strict(BaseModel):
    count: int


def _validation_error() -> BaseException:
    """A real pydantic ``ValidationError``, raised by the model it validates."""
    try:
        _Strict.model_validate({"count": "not-an-int"})
    except ValidationError as exc:
        return exc
    message = "pydantic accepted an invalid int"
    raise AssertionError(message)


def _completions() -> list[Any]:
    return [
        e for e in read_events() if e.type == OrchestratorEventType.SESSION_COMPLETED
    ]


@pytest.fixture
def save_calls(monkeypatch: pytest.MonkeyPatch) -> list[CwState]:
    """Snapshots of the state at the moment ``save_state`` ran (deep copies).

    Appending the live object would alias the in-memory session, so an assertion
    could not tell what was persisted from what was mutated afterwards.
    """
    calls: list[CwState] = []
    monkeypatch.setattr(
        evidenced_completion,
        "save_state",
        lambda st: calls.append(st.model_copy(deep=True)),
    )
    return calls


class TestCompletes:
    def test_completes_a_finished_fix_session(
        self, tmp_path: Path, save_calls: list[CwState]
    ) -> None:
        _stamp(tmp_path)
        session = _fix_session(tmp_path)
        state = CwState(sessions=[session])
        deferred = DeferredReconcileJobs()

        assert _sweep(state, deferred=deferred) == ["fix-sess"]

        assert session.status is SessionStatus.COMPLETED
        assert session.completed_reason is CompletionReason.NORMAL
        assert session.completed_at == _NOW
        [event] = _completions()
        assert event.payload["reason"] == "fix_turn_ended"
        assert event.payload["crashed"] is False
        assert event.payload["ticket_id"] == "T-1"
        assert event.payload["session_id"] == "fix-sess"
        assert is_surface_stop_queued(deferred, _SHORT)
        assert save_calls == [state]

    @pytest.mark.parametrize(
        ("overrides", "drop"),
        [
            ({"status": "busy"}, ()),
            ({"status": "idle"}, ()),
            ({"status": "waiting"}, ()),
            ({}, ("status",)),
        ],
    )
    def test_status_value_is_irrelevant(
        self,
        tmp_path: Path,
        save_calls: list[CwState],
        overrides: dict[str, object],
        drop: tuple[str, ...],
    ) -> None:
        _stamp(tmp_path)
        state = CwState(sessions=[_fix_session(tmp_path)])

        agents = [agent_entry(fixture=FINISHED_JOB_FIXTURE, drop=drop, **overrides)]

        assert _sweep(state, agents=agents) == ["fix-sess"]

    @pytest.mark.parametrize("waiting_for", [None, ""])
    def test_falsy_waiting_for_still_completes(
        self, tmp_path: Path, save_calls: list[CwState], waiting_for: object
    ) -> None:
        _stamp(tmp_path)
        state = CwState(sessions=[_fix_session(tmp_path)])

        agents = [agent_entry(waitingFor=waiting_for)]

        assert _sweep(state, agents=agents) == ["fix-sess"]


class TestEvidenceGuards:
    @pytest.mark.parametrize(
        ("overrides", "drop"),
        [
            ({"state": "working"}, ()),
            ({"state": "blocked"}, ()),
            ({"state": "Done"}, ()),
            ({"state": None}, ()),
            ({}, ("state",)),
            ({"waitingFor": "permission prompt"}, ()),
            ({}, ("sessionId",)),
        ],
    )
    def test_no_completion_without_done_evidence(
        self,
        tmp_path: Path,
        save_calls: list[CwState],
        overrides: dict[str, object],
        drop: tuple[str, ...],
    ) -> None:
        _stamp(tmp_path)
        session = _fix_session(tmp_path)

        assert (
            _sweep(
                CwState(sessions=[session]),
                agents=[
                    agent_entry(fixture=FINISHED_JOB_FIXTURE, drop=drop, **overrides)
                ],
            )
            == []
        )

        assert session.status is SessionStatus.ACTIVE
        assert save_calls == []
        assert _completions() == []

    def test_session_absent_from_roster_is_spared(
        self, tmp_path: Path, save_calls: list[CwState]
    ) -> None:
        _stamp(tmp_path)
        session = _fix_session(tmp_path)
        other = agent_entry(sessionId="99999999-3456-4789-8abc-def012345678")

        assert _sweep(CwState(sessions=[session]), agents=[other]) == []
        assert session.status is SessionStatus.ACTIVE


class TestSettleGate:
    def test_age_just_under_settle_delay_is_spared(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_calls: list[CwState]
    ) -> None:
        monkeypatch.setattr(ffs, "_transcript_age_seconds", lambda _s, _n: _SETTLE - 1)

        assert _sweep(CwState(sessions=[_fix_session(tmp_path)])) == []

    def test_age_at_settle_delay_completes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_calls: list[CwState]
    ) -> None:
        monkeypatch.setattr(
            ffs, "_transcript_age_seconds", lambda _s, _n: float(_SETTLE)
        )

        assert _sweep(CwState(sessions=[_fix_session(tmp_path)])) == ["fix-sess"]

    def test_unknown_age_fails_closed_and_logs(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        save_calls: list[CwState],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(ffs, "_transcript_age_seconds", lambda _s, _n: None)
        caplog.set_level(logging.DEBUG, logger=ffs.__name__)

        assert _sweep(CwState(sessions=[_fix_session(tmp_path)])) == []
        assert any(
            r.levelno == logging.DEBUG and "fix-sess" in r.getMessage()
            for r in caplog.records
        )

    def test_no_transcript_file_is_spared(
        self, tmp_path: Path, save_calls: list[CwState]
    ) -> None:
        assert _sweep(CwState(sessions=[_fix_session(tmp_path)])) == []


class TestBackgroundWorkGate:
    def test_outstanding_young_spawn_stamp_is_spared(
        self, tmp_path: Path, save_calls: list[CwState]
    ) -> None:
        _stamp(tmp_path)
        _write_agent_spawn_stamp(
            tmp_path / "wt", unresolved_count=1, stamped_at=_NOW - timedelta(minutes=5)
        )

        assert _sweep(CwState(sessions=[_fix_session(tmp_path)])) == []

    @pytest.mark.parametrize(
        ("count", "age_minutes"),
        [(1, _CONFIG.fix_loop_await_deadline_minutes + 1), (0, 5)],
    )
    def test_old_or_cleared_stamp_completes(
        self,
        tmp_path: Path,
        save_calls: list[CwState],
        count: int,
        age_minutes: int,
    ) -> None:
        _stamp(tmp_path)
        _write_agent_spawn_stamp(
            tmp_path / "wt",
            unresolved_count=count,
            stamped_at=_NOW - timedelta(minutes=age_minutes),
        )

        assert _sweep(CwState(sessions=[_fix_session(tmp_path)])) == ["fix-sess"]


class TestScope:
    @pytest.mark.parametrize(
        "overrides",
        [
            {"purpose": SessionPurpose.REVIEW},
            {"purpose": SessionPurpose.ORCHESTRATE},
            {"status": SessionStatus.COMPLETED},
            {"status": SessionStatus.TIMED_OUT},
            {"surface_ref": None},
            {"is_orchestrator": True},
        ],
    )
    def test_session_out_of_scope_is_spared(
        self,
        tmp_path: Path,
        save_calls: list[CwState],
        overrides: dict[str, object],
    ) -> None:
        _stamp(tmp_path)
        session = _fix_session(tmp_path, **overrides)
        before = session.status

        assert _sweep(CwState(sessions=[session])) == []
        assert session.status is before

    @pytest.mark.parametrize(
        "tasks",
        [
            [],
            [_row(fix_dispatch_session_id="other-fix")],
            [_row(status=QueueItemStatus.BLOCKED_ON_USER)],
            [_row(status=QueueItemStatus.PENDING)],
            [_row(client="client-b")],
        ],
    )
    def test_row_out_of_scope_is_spared(
        self, tmp_path: Path, save_calls: list[CwState], tasks: list[TicketTask]
    ) -> None:
        _stamp(tmp_path)

        assert _sweep(CwState(sessions=[_fix_session(tmp_path)]), tasks=tasks) == []

    @pytest.mark.parametrize(
        ("started_ago", "captured_at", "expected"),
        [
            (timedelta(seconds=5), _NOW, []),
            (timedelta(hours=1), _NOW, ["fix-sess"]),
            (timedelta(seconds=5), None, ["fix-sess"]),
        ],
    )
    def test_session_newer_than_roster_capture_is_spared(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        save_calls: list[CwState],
        started_ago: timedelta,
        captured_at: datetime | None,
        expected: list[str],
    ) -> None:
        # The age is patched: a real transcript older than started_at would
        # spare the session through the age lookup and hide this gate.
        monkeypatch.setattr(
            ffs, "_transcript_age_seconds", lambda _s, _n: float(_SETTLE)
        )
        session = _fix_session(tmp_path, started_at=_NOW - started_ago)

        assert (
            _sweep(CwState(sessions=[session]), roster_captured_at=captured_at)
            == expected
        )


class TestIdempotence:
    def test_second_call_is_a_no_op(
        self, tmp_path: Path, save_calls: list[CwState]
    ) -> None:
        _stamp(tmp_path)
        state = CwState(sessions=[_fix_session(tmp_path)])
        deferred = DeferredReconcileJobs()

        assert _sweep(state, deferred=deferred) == ["fix-sess"]
        assert _sweep(state, deferred=deferred) == []

        assert len(_completions()) == 1
        assert len(save_calls) == 1
        assert len(deferred.post_lock) == 1

    def test_stop_already_queued_is_not_duplicated(
        self, tmp_path: Path, save_calls: list[CwState]
    ) -> None:
        from cw.reconcile.deferred import defer_surface_stop

        _stamp(tmp_path)
        deferred = DeferredReconcileJobs()
        defer_surface_stop(deferred, _SHORT)

        assert _sweep(
            CwState(sessions=[_fix_session(tmp_path)]), deferred=deferred
        ) == ["fix-sess"]
        assert len(deferred.post_lock) == 1


class TestEventFailure:
    def test_record_failure_is_logged_and_stop_still_queued(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        save_calls: list[CwState],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            message = "inbox full"
            raise OSError(message)

        monkeypatch.setattr(evidenced_completion, "record_event", _boom)
        _stamp(tmp_path)
        session = _fix_session(tmp_path)
        deferred = DeferredReconcileJobs()
        caplog.set_level(logging.WARNING, logger=evidenced_completion.__name__)

        assert _sweep(CwState(sessions=[session]), deferred=deferred) == ["fix-sess"]

        assert session.status is SessionStatus.COMPLETED
        assert is_surface_stop_queued(deferred, _SHORT)
        assert any(r.levelno == logging.WARNING for r in caplog.records)


class TestMustFixRegressions:
    """#4034 review MUST_FIX: stop queued on any exception; audit before persist."""

    @pytest.mark.parametrize(
        "make_error",
        [
            pytest.param(lambda: OSError("inbox full"), id="OSError"),
            pytest.param(lambda: TimeoutError("lock held"), id="TimeoutError"),
            pytest.param(lambda: ValueError("bad payload"), id="ValueError"),
            pytest.param(_validation_error, id="ValidationError"),
        ],
    )
    def test_named_emit_failure_persists_completed_and_queues_stop(
        self,
        make_error: Callable[[], BaseException],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        save_calls: list[CwState],
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            raise make_error()

        monkeypatch.setattr(evidenced_completion, "record_event", _boom)
        _stamp(tmp_path)
        session = _fix_session(tmp_path)
        deferred = DeferredReconcileJobs()

        assert _sweep(CwState(sessions=[session]), deferred=deferred) == ["fix-sess"]

        assert len(save_calls) == 1
        persisted = save_calls[0].sessions[0]
        assert persisted.status is SessionStatus.COMPLETED
        assert persisted.completed_reason is CompletionReason.NORMAL
        assert is_surface_stop_queued(deferred, _SHORT)

    def test_unnamed_emit_failure_propagates_before_any_mutation(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        save_calls: list[CwState],
    ) -> None:
        def _boom(*_a: object, **_k: object) -> None:
            message = "unexpected"
            raise RuntimeError(message)

        monkeypatch.setattr(evidenced_completion, "record_event", _boom)
        _stamp(tmp_path)
        session = _fix_session(tmp_path)
        deferred = DeferredReconcileJobs()

        with pytest.raises(RuntimeError, match="unexpected"):
            _sweep(CwState(sessions=[session]), deferred=deferred)

        assert session.status is SessionStatus.ACTIVE
        assert save_calls == []
        assert not is_surface_stop_queued(deferred, _SHORT)

    def test_event_recorded_before_state_saved(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        order: list[str] = []
        monkeypatch.setattr(
            evidenced_completion,
            "record_event",
            lambda *_a, **_k: order.append("event"),
        )
        monkeypatch.setattr(
            evidenced_completion, "save_state", lambda _s: order.append("save")
        )
        _stamp(tmp_path)
        session = _fix_session(tmp_path)

        assert _sweep(CwState(sessions=[session])) == ["fix-sess"]

        assert order == ["event", "save"]

    def test_first_matching_row_names_the_completed_ticket(
        self, tmp_path: Path, save_calls: list[CwState]
    ) -> None:
        _stamp(tmp_path)
        state = CwState(sessions=[_fix_session(tmp_path)])
        first = _row(ticket_id="FIRST", fix_dispatch_session_id="fix-sess")
        second = _row(ticket_id="SECOND", fix_dispatch_session_id="fix-sess")

        assert _sweep(state, tasks=[first, second]) == ["fix-sess"]

        [event] = _completions()
        assert event.payload["ticket_id"] == "FIRST"
