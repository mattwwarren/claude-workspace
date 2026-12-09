"""``cw doctor`` must not act on a row reconcile owns (#3963, #3842).

Two shields, both mirrored from the reconcile backstops:

* a row mid fix-loop handoff (``pending_fix_dispatch`` or
  ``fix_dispatch_session_id`` set) is owned by ``cw.reconcile.fix_dispatch``;
* a row whose COMPLETED session's ``session.completed`` event the dispatch
  cursor has not consumed still owes its routing (the #2994 backstop shield).

The detectors must not report such a row, and the reap revert loop must not
revert it even when handed a finding for it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from cw.config import load_state
from cw.dev_queue import load_dev_queue
from cw.doctor import WedgeFinding, _reap_session_by_selector, _reap_wedge_findings
from cw.doctor.wedge import (
    _check_wedge_task_running_completed_session,
    _check_wedge_task_running_no_session,
)
from cw.events import advance_cursor, read_events, record_event
from cw.models import (
    CwState,
    DevQueueStore,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
)
from cw.models.tasks.records import PendingFixDispatch
from cw.native_daemon import FakeNativeDaemonClient
from cw.reconcile.tasks.backstops import backstop_targets
from tests._shared.session_seeding import _make_daemon_session
from tests._ticket_view_helpers import ACME, make_task, seed_queue

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import Session, TicketTask

_T0 = datetime(2026, 1, 1, tzinfo=UTC)
_OLD = datetime(2020, 1, 1, tzinfo=UTC)  # well past SPAWN_GRACE_SECONDS
_REVIEW = "rev-1"
_FIX = "fix-1"
_TICKET = "ACM-1"


def _pending_fix() -> PendingFixDispatch:
    return PendingFixDispatch(
        prompt="fix the nits",
        label="review",
        cycle=1,
        requested_by_session_id=_REVIEW,
        requested_at=_T0,
    )


def _running(**overrides: object) -> TicketTask:
    kwargs: dict[str, object] = {
        "ticket_id": _TICKET,
        "client": ACME,
        "status": QueueItemStatus.RUNNING,
        "session_id": _REVIEW,
        "created_at": _OLD,
    }
    kwargs.update(overrides)
    return make_task(**kwargs)


def _review_session(status: SessionStatus = SessionStatus.COMPLETED) -> Session:
    return _make_daemon_session(
        id=_REVIEW,
        name=f"{ACME}/review/{_TICKET}",
        client=ACME,
        status=status,
        completed_at=_T0,
    )


def _fix_session(status: SessionStatus = SessionStatus.ACTIVE) -> Session:
    return _make_daemon_session(
        id=_FIX, name=f"{ACME}/fix/{_TICKET}", client=ACME, status=status
    )


def _state(*sessions: Session) -> CwState:
    return CwState(sessions=list(sessions))


def _queue(*tasks: TicketTask) -> DevQueueStore:
    return DevQueueStore(tasks=list(tasks))


class TestFixHeldRowIsNotReported:
    """A held row is reconcile's, so no class-2 or class-3 finding (#3963)."""

    def test_class3_skips_a_row_holding_a_fix_session(self) -> None:
        row = _running(fix_dispatch_session_id=_FIX)
        findings = _check_wedge_task_running_completed_session(
            _state(_review_session(), _fix_session()), _queue(row)
        )
        assert findings == []

    def test_class3_skips_a_row_with_only_a_pending_dispatch(self) -> None:
        row = _running(pending_fix_dispatch=_pending_fix())
        findings = _check_wedge_task_running_completed_session(
            _state(_review_session()), _queue(row)
        )
        assert findings == []

    def test_class3_still_reports_an_unheld_row(self) -> None:
        findings = _check_wedge_task_running_completed_session(
            _state(_review_session()), _queue(_running())
        )
        assert [f.ticket_id for f in findings] == [_TICKET]
        assert findings[0].client == ACME

    def test_class2_skips_a_held_row_whose_session_is_missing(self) -> None:
        row = _running(session_id=None, fix_dispatch_session_id=_FIX)
        assert _check_wedge_task_running_no_session(_state(), _queue(row)) == []

    def test_class2_skips_a_held_row_whose_session_id_is_absent_from_state(
        self,
    ) -> None:
        """session_id set (past spawn grace) but missing from state: still shielded."""
        row = _running(session_id=_REVIEW, fix_dispatch_session_id=_FIX)
        assert _check_wedge_task_running_no_session(_state(), _queue(row)) == []

    def test_class2_reports_the_same_row_without_the_held_fields(self) -> None:
        row = _running(session_id=_REVIEW)
        findings = _check_wedge_task_running_no_session(_state(), _queue(row))
        assert [(f.ticket_id, f.session_id) for f in findings] == [(_TICKET, _REVIEW)]

    def test_class2_still_reports_an_unheld_row_with_no_session(self) -> None:
        row = _running(session_id=None)
        findings = _check_wedge_task_running_no_session(_state(), _queue(row))
        assert [f.ticket_id for f in findings] == [_TICKET]


class TestUnconsumedCompletionIsNotReported:
    """The dispatch cursor has not consumed the completion event (#3842)."""

    def test_pending_event_suppresses_the_class3_finding(self) -> None:
        record_event(OrchestratorEventType.SESSION_COMPLETED, {"session_id": _REVIEW})
        findings = _check_wedge_task_running_completed_session(
            _state(_review_session()), _queue(_running())
        )
        assert findings == []

    def test_consumed_event_lets_the_class3_finding_through(self) -> None:
        event = record_event(
            OrchestratorEventType.SESSION_COMPLETED, {"session_id": _REVIEW}
        )
        advance_cursor("dispatch", event.id)
        findings = _check_wedge_task_running_completed_session(
            _state(_review_session()), _queue(_running())
        )
        assert [f.ticket_id for f in findings] == [_TICKET]

    def test_recovery_disposition_overrides_the_pending_event(self) -> None:
        record_event(OrchestratorEventType.SESSION_COMPLETED, {"session_id": _REVIEW})
        session = _review_session()
        dispositioned = session.model_copy(
            update={"recovery_disposition": "codex_harvest_orphan"}
        )
        findings = _check_wedge_task_running_completed_session(
            _state(dispositioned), _queue(_running())
        )
        assert [f.ticket_id for f in findings] == [_TICKET]

    def test_timed_out_session_with_pending_event_keeps_its_class2_finding(
        self,
    ) -> None:
        record_event(OrchestratorEventType.SESSION_COMPLETED, {"session_id": _REVIEW})
        timed_out = _review_session(SessionStatus.TIMED_OUT)
        findings = _check_wedge_task_running_no_session(
            _state(timed_out), _queue(_running())
        )
        assert [f.ticket_id for f in findings] == [_TICKET]


class TestReapLevelRevertGuard:
    """The revert loop re-checks the shield on the freshly loaded row (#3963)."""

    def test_reap_leaves_a_held_row_running_and_its_session_id_unchanged(
        self, tmp_config_dir: Path
    ) -> None:
        seed_queue([_running(fix_dispatch_session_id=_FIX)])
        finding = WedgeFinding(
            wedge_class="wedge/task-running-completed-session",
            session_id=_REVIEW,
            ticket_id=_TICKET,
            recipe="fix",
            state_file="state",
            client=ACME,
        )

        assert _reap_wedge_findings([finding]) is None

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.RUNNING
        assert row.session_id == _REVIEW
        assert row.fix_dispatch_session_id == _FIX

    def test_reap_reverts_an_unheld_row(self, tmp_config_dir: Path) -> None:
        seed_queue([_running()])
        finding = WedgeFinding(
            wedge_class="wedge/task-running-completed-session",
            session_id=_REVIEW,
            ticket_id=_TICKET,
            recipe="fix",
            state_file="state",
            client=ACME,
        )

        _reap_wedge_findings([finding])

        assert load_dev_queue().tasks[0].status == QueueItemStatus.PENDING


class TestAgreesWithTheBackstop:
    """One COMPLETED, unconsumed session is excluded by the backstop and the doctor."""

    def test_backstop_and_doctor_exclude_the_same_pending_session(
        self, tmp_config_dir: Path
    ) -> None:
        now = _T0 + timedelta(seconds=600)
        session = _review_session()
        row = _running()
        state = _state(session)

        # Precondition: without a pending event the backstop does target it,
        # so the exclusion below is caused by the event alone.
        targets, _ = backstop_targets(state, [row], SessionStatus.COMPLETED, now=now)
        assert _REVIEW in {s.id for s in targets}

        event = record_event(
            OrchestratorEventType.SESSION_COMPLETED, {"session_id": _REVIEW}
        )
        targets, _ = backstop_targets(state, [row], SessionStatus.COMPLETED, now=now)
        assert _REVIEW not in {s.id for s in targets}
        assert _check_wedge_task_running_completed_session(state, _queue(row)) == []

        advance_cursor("dispatch", event.id)
        targets, _ = backstop_targets(state, [row], SessionStatus.COMPLETED, now=now)
        assert _REVIEW in {s.id for s in targets}
        assert len(_check_wedge_task_running_completed_session(state, _queue(row))) == 1


class TestSelectorReapKeepsAHeldRow:
    """``_reap_session_by_selector`` must not revert a held row either (#3963).

    A review session still ACTIVE in state but absent from the roster is
    reapable (class 6/8 or ``cw doctor --reap <id>``). When its own RUNNING row
    is mid fix-loop handoff, the reap completes the session but leaves the row.
    """

    def _reap(
        self,
        monkeypatch: pytest.MonkeyPatch,
        row: TicketTask,
    ) -> list[str]:
        monkeypatch.setattr(
            "cw.doctor.loop_health.get_native_daemon_client", FakeNativeDaemonClient
        )
        # The selector derives the ticket from the ``auto-dev`` session name.
        session = _review_session(SessionStatus.ACTIVE)
        session.name = f"{ACME}/auto-dev/{_TICKET}"
        seed_queue([row], [session])

        assert _reap_session_by_selector(_REVIEW) is True

        events = read_events(
            consumer="test_selector_reap_held",
            event_types=[OrchestratorEventType.SESSION_REAP_AUTHORIZED],
        )
        assert len(events) == 1
        mutations = events[0].payload["mutations"]
        assert isinstance(mutations, list)
        return [str(m) for m in mutations]

    def _assert_session_completed(self) -> None:
        status = next(s.status for s in load_state().sessions if s.id == _REVIEW)
        assert status == SessionStatus.COMPLETED

    @pytest.mark.parametrize(
        "held",
        [
            pytest.param({"fix_dispatch_session_id": _FIX}, id="fix-session"),
            pytest.param({"pending_fix_dispatch": _pending_fix()}, id="pending"),
        ],
    )
    def test_held_row_stays_running_and_bound(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        held: dict[str, object],
    ) -> None:
        mutations = self._reap(monkeypatch, _running(**held))

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.RUNNING
        assert row.session_id == _REVIEW
        self._assert_session_completed()
        assert "task_revert_skipped_held" in mutations
        assert "task_reverted_to_pending" not in mutations
        assert "blocked_task_reverted_to_pending" not in mutations

    def test_unheld_row_still_reverts(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mutations = self._reap(monkeypatch, _running())

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.PENDING
        assert row.session_id is None
        self._assert_session_completed()
        assert "task_reverted_to_pending" in mutations
        assert "task_revert_skipped_held" not in mutations
