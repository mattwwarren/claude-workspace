"""The plan review state machine's next action (RFC 0024 P8).

One decision order for both plan lanes, extracted from the codex round loop
(:func:`cw.codex_plan._rounds._terminal`) and its ledger verdict: a deadlock,
then an open decision, then the open blocking gaps against the revision
budget, otherwise proceed. Soundness and structural blocks sit outside it.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Final

from cw.plan_ledger import blocking_gaps, open_decisions

if TYPE_CHECKING:
    from cw.plan_ledger import PlanLedger

#: The most findings revisions one dispatch runs before it parks unconverged.
MAX_PLAN_REVISIONS: Final = 3


class NextAction(StrEnum):
    """What a binding Plan Reviewer review leaves the plan stage to do."""

    PROCEED = "proceed"
    REVISE = "revise"
    DECISION_PARK = "decision_park"
    DEADLOCK = "deadlock"
    UNCONVERGED = "unconverged"


def next_action(ledger: PlanLedger, revisions_used: int) -> NextAction:
    """The next action for *ledger* after *revisions_used* revisions."""
    if ledger.deadlocked_ids:
        return NextAction.DEADLOCK
    if open_decisions(ledger):
        return NextAction.DECISION_PARK
    if blocking_gaps(ledger):
        if revisions_used >= MAX_PLAN_REVISIONS:
            return NextAction.UNCONVERGED
        return NextAction.REVISE
    return NextAction.PROCEED


__all__ = ["MAX_PLAN_REVISIONS", "NextAction", "next_action"]
