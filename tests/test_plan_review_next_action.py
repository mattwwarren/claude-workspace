"""The plan review state machine's next action, and its codex parity (P8)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

import pytest

from cw.auto_dev_result.schema._vocab import PLAN_REVIEW_DEADLOCK_BLOCKER_REASON
from cw.codex_plan import _rounds
from cw.codex_plan._ledger_review import ledger_verdict
from cw.codex_plan._stations import PLAN_REVIEWER, StationBlock, StationsOutcome
from cw.plan_ledger import blocking_gaps, open_decisions
from cw.plan_review import MAX_PLAN_REVISIONS, NextAction, next_action
from cw.plan_review._view import gap_line
from tests._shared.plan_ledger_builders import make_ledger, make_ledger_finding

if TYPE_CHECKING:
    from cw.auto_dev_result.schema import AutoDevResult
    from cw.codex_plan._run import _Run
    from cw.plan_ledger import LedgerFinding, PlanLedger

_GAP = make_ledger_finding(
    "PF-aaaaaaaa-1", original_severity="MUST_FIX", effective_severity="MUST_FIX"
)
_GAP_2 = make_ledger_finding(
    "PF-aaaaaaaa-2", original_severity="MUST_FIX", effective_severity="MUST_FIX"
)
_DECISION = make_ledger_finding("PF-aaaaaaaa-3", kind="decision")
_SHOULD = make_ledger_finding("PF-aaaaaaaa-4")
_RECORD_ONLY = make_ledger_finding(
    "PF-aaaaaaaa-5",
    original_severity="MUST_FIX",
    effective_severity="MUST_FIX",
    record_only=True,
)
_OUTSIDE = make_ledger_finding(
    "PF-aaaaaaaa-6",
    original_severity="MUST_FIX",
    effective_severity="SHOULD_FIX",
    outside_delta=True,
)


def _ledger(*records: LedgerFinding, deadlocked: tuple[str, ...] = ()) -> PlanLedger:
    return make_ledger(*(records or (_SHOULD,)), deadlocked_ids=deadlocked)


_LEDGERS = {
    "deadlock": _ledger(_GAP, _DECISION, deadlocked=(_GAP.id,)),
    "decision_only": _ledger(_DECISION),
    "mixed": _ledger(_GAP, _DECISION),
    "gaps": _ledger(_GAP, _GAP_2),
    "clean": _ledger(_SHOULD),
    "record_only": _ledger(_RECORD_ONLY),
    "outside_delta": _ledger(_OUTSIDE),
}


@pytest.mark.parametrize(
    ("name", "revisions", "expected"),
    [
        ("deadlock", 0, NextAction.DEADLOCK),
        ("deadlock", MAX_PLAN_REVISIONS, NextAction.DEADLOCK),
        ("decision_only", 0, NextAction.DECISION_PARK),
        ("mixed", 0, NextAction.DECISION_PARK),
        ("mixed", MAX_PLAN_REVISIONS, NextAction.DECISION_PARK),
        ("gaps", 0, NextAction.REVISE),
        ("gaps", MAX_PLAN_REVISIONS - 1, NextAction.REVISE),
        ("gaps", MAX_PLAN_REVISIONS, NextAction.UNCONVERGED),
        ("gaps", MAX_PLAN_REVISIONS + 1, NextAction.UNCONVERGED),
        ("clean", 0, NextAction.PROCEED),
        ("clean", MAX_PLAN_REVISIONS, NextAction.PROCEED),
        ("record_only", 0, NextAction.PROCEED),
        ("outside_delta", 0, NextAction.PROCEED),
    ],
)
def test_next_action_order(name: str, revisions: int, expected: NextAction) -> None:
    assert MAX_PLAN_REVISIONS == 3
    assert next_action(_LEDGERS[name], revisions) is expected


# --- codex equivalence -------------------------------------------------------

_DEADLOCK_EXIT = "deadlock"
_PARK_EXIT = "park"
_CALLER = "caller"
_UNSOUND_EXIT = "blocking"
_UNCONVERGED_EXIT = "unconverged"
_REVISE = "revise"


def _pre_change_exit(block: StationBlock, revisions: int) -> str:
    """The pre-P8 inline order of ``_rounds._terminal``, written out."""
    if block.reason == PLAN_REVIEW_DEADLOCK_BLOCKER_REASON:
        return _DEADLOCK_EXIT
    if block.decision_section and block.role == PLAN_REVIEWER:
        return _PARK_EXIT
    if not block.must_fix:
        return _CALLER
    if block.role != PLAN_REVIEWER:
        return _UNSOUND_EXIT
    if revisions >= MAX_PLAN_REVISIONS:
        return _UNCONVERGED_EXIT
    return _REVISE


_EXIT_OF = {
    NextAction.DEADLOCK: _DEADLOCK_EXIT,
    NextAction.DECISION_PARK: _PARK_EXIT,
    NextAction.UNCONVERGED: _UNCONVERGED_EXIT,
    NextAction.REVISE: _REVISE,
}

_RUN = cast(
    "_Run",
    SimpleNamespace(
        task=SimpleNamespace(ticket_id="ACM-1"), client=SimpleNamespace(name="acme")
    ),
)


@pytest.mark.parametrize(
    ("name", "revisions", "expected"),
    [
        ("deadlock", 0, _DEADLOCK_EXIT),
        ("deadlock", 3, _DEADLOCK_EXIT),
        ("decision_only", 0, _PARK_EXIT),
        ("mixed", 0, _PARK_EXIT),
        ("gaps", 0, _REVISE),
        ("gaps", 2, _REVISE),
        ("gaps", 3, _UNCONVERGED_EXIT),
    ],
)
def test_a_ledger_block_takes_the_pre_change_exit(
    name: str, revisions: int, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = _LEDGERS[name]
    block = ledger_verdict(_RUN, ledger)
    assert block is not None
    assert block.ledger is ledger
    gaps = blocking_gaps(ledger)
    if not ledger.deadlocked_ids:
        assert block.must_fix == tuple(gap_line(record) for record in gaps)
    assert bool(block.decision_section) == bool(open_decisions(ledger))
    deadlocked = block.reason == PLAN_REVIEW_DEADLOCK_BLOCKER_REASON
    assert deadlocked == bool(ledger.deadlocked_ids)
    assert _terminal_exit(block, revisions, monkeypatch) == expected
    assert _EXIT_OF[next_action(ledger, revisions)] == expected


def _terminal_exit(
    block: StationBlock, revisions: int, monkeypatch: pytest.MonkeyPatch
) -> str:
    """The exit label the real ``codex_plan._rounds._terminal`` takes for *block*.

    The three exit helpers are stubbed to name themselves, so the label is what
    ``_terminal`` itself chose; a returned block means "revise".
    """
    rounds = "cw.codex_plan._rounds"
    monkeypatch.setattr(f"{rounds}._deadlock_exit", lambda *_a: _DEADLOCK_EXIT)
    monkeypatch.setattr(f"{rounds}.park_exit", lambda *_a, **_k: _PARK_EXIT)
    monkeypatch.setattr(
        f"{rounds}.blocking_findings_exit", lambda *_a, **_k: _UNCONVERGED_EXIT
    )
    monkeypatch.setattr(
        f"{rounds}._with_station_record", lambda exit_, _stations: exit_
    )
    outcome = StationsOutcome(block=block)
    taken = _rounds._terminal(
        _RUN, cast("AutoDevResult", None), "plan", outcome, revisions, 0
    )
    if isinstance(taken, StationBlock):
        return _REVISE
    if isinstance(taken, tuple):
        return _CALLER
    return str(taken)


def test_a_clean_ledger_gives_no_block() -> None:
    assert ledger_verdict(_RUN, _LEDGERS["clean"]) is None


@pytest.mark.parametrize(
    "block",
    [
        StationBlock(
            "plan_unreviewable",
            "invalid statuses",
            retry_eligible=False,
            role=PLAN_REVIEWER,
        ),
        StationBlock("codex_error", "boom", retry_eligible=False),
        StationBlock(
            "plan_unsound",
            "x",
            retry_eligible=False,
            role="Plan Soundness Reviewer",
            must_fix=("- line",),
        ),
    ],
    ids=["invalid-statuses", "codex-error", "soundness"],
)
def test_a_block_without_a_ledger_keeps_the_inline_branches(
    block: StationBlock,
) -> None:
    assert block.ledger is None
    assert _pre_change_exit(block, 0) in {_CALLER, _UNSOUND_EXIT}
