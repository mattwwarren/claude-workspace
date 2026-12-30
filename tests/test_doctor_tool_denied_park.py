"""``tool_denied`` dead-session park recipe (#2617).

1:1 test module of the provenance branch in
``_check_wedge_dead_session_blocked_on_user`` (``cw.doctor.wedge.blocked_on_user``).
A ``tool_denied`` row keeps its class-5 finding and reap selection, but its
recipe points at the Comment provenance rule instead of the generic reap hint.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.auto_dev_result.schema import KNOWN_BLOCKER_REASONS
from cw.config import load_state
from cw.dev_queue import load_dev_queue
from cw.dev_queue.dispositions import FINALIZE_GATE_HELD_DISPOSITION
from cw.doctor import ReapScope, WedgeFinding, run_doctor
from cw.doctor.wedge._constants import (
    _TOOL_DENIED_BLOCKER_REASON,
    _WEDGE_BLOCKED_DEAD_SESSION,
    _WEDGE_OPERATOR_GATED_PARK,
)
from cw.doctor.wedge.blocked_on_user import (
    _check_wedge_dead_session_blocked_on_user,
    _check_wedge_operator_gated_park,
)
from cw.models import DevQueueStore, QueueItemStatus, Stage
from tests._doctor_helpers import stub_daemon_roster
from tests._ticket_view_helpers import (
    ACME,
    ACME_TICKET,
    bound_session_for,
    make_blocked,
    seed_queue,
)

if TYPE_CHECKING:
    from pathlib import Path

_GENERIC_RECIPE = (
    "BLOCKED_ON_USER task with dead session may hold a lane slot. "
    "Run: cw doctor --reap to revert task to PENDING."
)


def _dead_findings() -> list[WedgeFinding]:
    return list(
        _check_wedge_dead_session_blocked_on_user(load_state(), load_dev_queue())
    )


def test_tool_denied_pin() -> None:
    """Drift guard: the doctor-local constant mirrors the schema reason literal."""
    assert _TOOL_DENIED_BLOCKER_REASON == "tool_denied"
    assert _TOOL_DENIED_BLOCKER_REASON in KNOWN_BLOCKER_REASONS


def test_tool_denied_dead_session_row_gets_provenance_recipe(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_daemon_roster(tmp_path, monkeypatch)
    task = make_blocked(
        session_id="sess-gone",
        blocked_reason=_TOOL_DENIED_BLOCKER_REASON,
        attempts=3,
    )
    seed_queue([task])

    (finding,) = _dead_findings()
    assert finding.wedge_class == _WEDGE_BLOCKED_DEAD_SESSION
    recipe = finding.recipe
    assert "tool_denied" in recipe
    assert "Comment provenance rule in docs/headless-contract.md" in recipe
    assert f"cw dev-queue resolve {ACME_TICKET} -c {ACME}" in recipe
    assert f"cw dev-queue requeue {ACME_TICKET} -c {ACME}" in recipe
    assert "3 attempt(s)" in recipe
    assert "reap" not in recipe
    # Only a row command carries the decision; a typed comment directs nothing.
    assert "type it" not in recipe
    assert "ticket comment and" not in recipe


@pytest.mark.parametrize("stage", [Stage.IMPL, Stage.REVIEW])
def test_tool_denied_off_plan_row_is_not_sent_to_resolve(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stage: Stage,
) -> None:
    """``resolve`` refuses every stage but plan, so the recipe must not name it."""
    stub_daemon_roster(tmp_path, monkeypatch)
    task = make_blocked(
        session_id="sess-gone",
        blocked_reason=_TOOL_DENIED_BLOCKER_REASON,
        stage=stage,
    )
    seed_queue([task])

    (finding,) = _dead_findings()
    target = f"{ACME_TICKET} -c {ACME}"
    assert (
        f"cw review constrain {target} --file <decisions.md> "
        f"followed by cw dev-queue requeue {target}"
    ) in finding.recipe
    assert "cw dev-queue resolve" not in finding.recipe


def test_tool_denied_finalize_row_is_told_no_row_command_is_read(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No FINALIZE worker reads a constraint: requeue, or regress to impl."""
    stub_daemon_roster(tmp_path, monkeypatch)
    task = make_blocked(
        session_id="sess-gone",
        blocked_reason=_TOOL_DENIED_BLOCKER_REASON,
        stage=Stage.FINALIZE,
    )
    seed_queue([task])

    (finding,) = _dead_findings()
    target = f"{ACME_TICKET} -c {ACME}"
    assert (
        "then correct the cause of the denial (the text the denial cites) and run "
        f"cw dev-queue requeue {target}; no row command records a decision the "
        "finalize stage reads. "
    ) in finding.recipe
    assert (
        f"cw review constrain {target} --file <decisions.md> "
        f"followed by cw dev-queue requeue {target} --stage impl --regress"
    ) in finding.recipe
    assert "record the decision with" not in finding.recipe
    assert "cw dev-queue resolve" not in finding.recipe


@pytest.mark.parametrize("reason", [None, "agent_block", "plan_unsound"])
def test_other_blocked_reasons_keep_the_generic_recipe(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reason: str | None,
) -> None:
    stub_daemon_roster(tmp_path, monkeypatch)
    seed_queue([make_blocked(session_id="sess-gone", blocked_reason=reason)])

    (finding,) = _dead_findings()
    assert finding.recipe == _GENERIC_RECIPE


def test_tool_denied_row_with_live_session_is_not_a_finding(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dead-session heuristic is unchanged: a live surface is not a finding."""
    daemon = stub_daemon_roster(tmp_path, monkeypatch)
    surface_ref = daemon.seed_live_worker(tmp_path)
    task = make_blocked(blocked_reason=_TOOL_DENIED_BLOCKER_REASON)
    seed_queue([task], [bound_session_for(task, surface_ref=surface_ref)])

    assert _dead_findings() == []


def test_tool_denied_row_still_excluded_when_operator_gated(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operator-gated disposition wins: class 5 excludes it, class 13 advises it.

    GitHub #3774: the row binds an ACTIVE worker (the default ``sess-1``), so it
    holds its lane slot and class 13 still advises it.
    """
    stub_daemon_roster(tmp_path, monkeypatch)
    task = make_blocked(
        disposition=FINALIZE_GATE_HELD_DISPOSITION,
        blocked_reason=_TOOL_DENIED_BLOCKER_REASON,
    )
    seed_queue([task], [bound_session_for(task)])

    assert _dead_findings() == []
    advisory = _check_wedge_operator_gated_park(
        load_state(), DevQueueStore(tasks=[task])
    )
    assert [f.wedge_class for f in advisory] == [_WEDGE_OPERATOR_GATED_PARK]


def test_settled_tool_denied_gate_park_is_not_advised(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A settled park holds no slot, so neither class 5 nor class 13 reports it.

    GitHub #3774. With ``session_id=None`` the row has no live worker and no
    unsettled claim, so there is nothing for the advisory to explain. The row
    stays visible in ``cw dev-queue status`` (the ``parked (slot free)`` line).
    """
    stub_daemon_roster(tmp_path, monkeypatch)
    task = make_blocked(
        session_id=None,
        disposition=FINALIZE_GATE_HELD_DISPOSITION,
        blocked_reason=_TOOL_DENIED_BLOCKER_REASON,
    )
    seed_queue([task])

    assert _dead_findings() == []
    advisory = _check_wedge_operator_gated_park(
        load_state(), DevQueueStore(tasks=[task])
    )
    assert advisory == []


def test_reap_still_selects_the_same_row_set(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Characterization (#2617): a hint-only change. Reap row selection is
    deliberately unchanged: a ``tool_denied`` dead-session row is still reverted
    to PENDING with its session binding cleared."""
    stub_daemon_roster(tmp_path, monkeypatch)
    seed_queue(
        [
            make_blocked(
                session_id="sess-gone", blocked_reason=_TOOL_DENIED_BLOCKER_REASON
            )
        ]
    )

    (finding,) = _dead_findings()
    assert finding.wedge_class == _WEDGE_BLOCKED_DEAD_SESSION
    assert finding.ticket_id == ACME_TICKET

    run_doctor(reap=True, scope=ReapScope(ACME, ACME_TICKET))

    (row,) = load_dev_queue().tasks
    assert row.status == QueueItemStatus.PENDING
    assert row.session_id is None
