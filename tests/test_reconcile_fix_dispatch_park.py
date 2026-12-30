"""Tests for cw.reconcile.fix_dispatch_park — the two parked fix-dispatch rows.

1:1 with ``cw.reconcile.fix_dispatch_park``. The end-to-end dispatch paths are
covered in ``tests/test_reconcile_fix_dispatch.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from cw.events import read_events
from cw.models import OrchestratorEventType, QueueItemStatus
from cw.reconcile import fix_dispatch, fix_dispatch_park
from tests._reconcile_helpers import (
    _FIX_LOOP_CLIENT as _CLIENT,
)
from tests._reconcile_helpers import (
    _FIX_LOOP_TICKET as _TICKET,
)
from tests._reconcile_helpers import (
    _make_pending_fix_dispatch,
    _only_task,
    _seed_task,
)

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import PendingFixDispatch, TicketTask

_DISPOSITION_REF = "fix_dispatch_ref_unresolved"
_DISPOSITION_CONFLICT = "fix_dispatch_merge_conflict"


def _pending(**overrides: Any) -> PendingFixDispatch:
    kwargs: dict[str, Any] = {
        "label": f"fix-{_TICKET}",
        "requested_at": datetime(2026, 8, 26, tzinfo=UTC),
    }
    kwargs.update(overrides)
    return _make_pending_fix_dispatch(**kwargs)


def _task(**overrides: Any) -> TicketTask:
    """A detached row for the pure predicate tests (not persisted)."""
    _seed_task(**overrides)
    return _only_task()


# --- is_parked_handoff ------------------------------------------------------


def test_is_parked_handoff_true_for_both_park_dispositions(
    tmp_config_dir: Path,
) -> None:
    for disposition in (_DISPOSITION_REF, _DISPOSITION_CONFLICT):
        task = _task(
            status=QueueItemStatus.BLOCKED_ON_USER,
            disposition=disposition,
            pending_fix_dispatch=_pending(),
        )
        assert fix_dispatch_park.is_parked_handoff(task) is True


def test_is_parked_handoff_false_for_running_or_other_dispositions(
    tmp_config_dir: Path,
) -> None:
    running = _task(status=QueueItemStatus.RUNNING, pending_fix_dispatch=_pending())
    assert fix_dispatch_park.is_parked_handoff(running) is False

    other = _task(
        status=QueueItemStatus.BLOCKED_ON_USER,
        disposition="some_other_park",
        pending_fix_dispatch=_pending(),
    )
    assert fix_dispatch_park.is_parked_handoff(other) is False


# --- park_for_unresolved_ref: no-op paths -----------------------------------


def test_unresolved_ref_park_is_noop_when_row_no_longer_running(
    tmp_config_dir: Path,
) -> None:
    """The park matches RUNNING rows only.

    A row already reverted to PENDING is left to the ordinary stale-handoff drop
    rather than being retro-parked out from under it.
    """
    _seed_task(status=QueueItemStatus.PENDING, pending_fix_dispatch=_pending())

    parked = fix_dispatch_park.park_for_unresolved_ref(
        ticket_id=_TICKET,
        client=_CLIENT,
        pending=_pending(),
        detail="no ref",
    )

    assert parked is False
    task = _only_task()
    assert task.status == QueueItemStatus.PENDING
    assert task.disposition is None
    assert task.pending_fix_dispatch is not None


def test_unresolved_ref_park_is_noop_when_row_reclaimed_by_a_newer_session(
    tmp_config_dir: Path,
) -> None:
    """RUNNING alone does not identify the claim this job belongs to.

    The row was re-claimed by a newer REVIEW session, so it is RUNNING again.
    ``expected_session_id`` keeps the park from filing that healthy session.
    """
    _seed_task(pending_fix_dispatch=_pending(), session_id="newer-review-sess")

    parked = fix_dispatch_park.park_for_unresolved_ref(
        ticket_id=_TICKET,
        client=_CLIENT,
        pending=_pending(),  # requested_by_session_id="review-sess"
        detail="no ref",
    )

    assert parked is False
    task = _only_task()
    assert task.status == QueueItemStatus.RUNNING
    assert task.disposition is None
    assert task.session_id == "newer-review-sess"
    assert task.pending_fix_dispatch is not None
    assert read_events() == []


# --- park_for_merge_conflict ------------------------------------------------


def test_merge_conflict_park_parks_running_row_with_one_line_breadcrumbs(
    tmp_config_dir: Path,
) -> None:
    _seed_task(pending_fix_dispatch=_pending(), session_id="review-sess")

    parked = fix_dispatch_park.park_for_merge_conflict(
        ticket_id=_TICKET,
        client=_CLIENT,
        pending=_pending(),
        push_branch="dev/2017",
        detail="dispatch_fix_agent: would conflict.\nConflicting files:\na.py\nb.py",
    )

    assert parked is True
    task = _only_task()
    assert task.status == QueueItemStatus.BLOCKED_ON_USER
    assert task.disposition == _DISPOSITION_CONFLICT
    assert task.pending_fix_dispatch is not None
    assert task.unproductive_attempts == 0

    attention = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    assert len(attention) == 1
    crumbs = attention[0].payload["breadcrumbs"]
    assert attention[0].payload["paused_status"] == _DISPOSITION_CONFLICT
    assert "\n" not in crumbs
    assert " | " not in crumbs
    assert "git push origin HEAD:refs/heads/dev/2017" in crumbs
    assert f"cw dev-queue requeue {_TICKET} -c {_CLIENT}" in crumbs


def test_merge_conflict_park_is_noop_for_a_newer_claim(
    tmp_config_dir: Path,
) -> None:
    _seed_task(pending_fix_dispatch=_pending(), session_id="newer-review-sess")

    parked = fix_dispatch_park.park_for_merge_conflict(
        ticket_id=_TICKET,
        client=_CLIENT,
        pending=_pending(),
        push_branch="dev/2017",
        detail="would conflict",
    )

    assert parked is False
    task = _only_task()
    assert task.status == QueueItemStatus.RUNNING
    assert task.disposition is None
    assert read_events() == []


def test_stage_errored_helper_is_stage_fix_loop_shape(tmp_config_dir: Path) -> None:
    """The extracted ``stage.errored`` half keeps the fix-loop stage shape."""
    fix_dispatch._record_fix_stage_errored(
        session_id="review-sess",
        ticket_id=_TICKET,
        client=_CLIENT,
        error_kind="fix_dispatch_failed",
        cycle=1,
    )

    errored = read_events(event_types=[OrchestratorEventType.STAGE_ERRORED])
    assert len(errored) == 1
    assert errored[0].payload["error_kind"] == "fix_dispatch_failed"
    assert errored[0].payload["cycle"] == 1
