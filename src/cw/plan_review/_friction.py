"""The plan review friction tokens both plan lanes emit (RFC 0024 P8).

Each token is appended to the stage's ``friction_highlights``: on the codex
lane by the driver, on the Claude-native lane by the parent, verbatim from
``LedgerVerdict.friction`` / ``ReviseReceipt.friction``. A token carries only
cw-shaped values, never free model text.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Final

from cw.dev_queue.plan_station_evidence import PLAN_REVIEWER

if TYPE_CHECKING:
    from cw.plan_review._plan_assess import PlanFindingAssessment

#: The findings ledger (#4245) refused or failed a write:
#: ``plan_ledger_not_recorded: <exception class>``. On an advisory run or a
#: lineage close the stage goes on; a binding review blocks (#4254).
PLAN_LEDGER_NOT_RECORDED_PREFIX: Final = "plan_ledger_not_recorded: "
#: The Plan Reviewer ran without the ledger's context, which could not be read
#: (#4397): ``plan_ledger_context_unavailable: <exception class>``. The record
#: step decides what the failure means.
PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX: Final = "plan_ledger_context_unavailable: "
#: An advisory run's unusable reviewer output, ``reason=`` a ``VerdictReason``
#: (``reviewer_output_unparseable`` or ``reviewer_not_ok``).
ADVISORY_UNUSABLE_PREFIX: Final = "plan reviewer advisory output unusable: reason="
#: A codex advisory station wrote to the worktree and the read-only guard
#: restored it (#4397): ``plan_station_write_restored: <role>``.
PLAN_STATION_WRITE_RESTORED_PREFIX: Final = "plan_station_write_restored: "
#: A MUST_FIX the delta basis downgraded (#4254), distinct from P2's rule
#: downgrade: ``plan delta downgrade: Plan Reviewer <id> reason=<reason>
#: MUST_FIX->SHOULD_FIX``.
PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX: Final = "plan delta downgrade: "
#: A ``resolved`` status on an already-resolved id, ignored (#4254).
PLAN_STATUS_IGNORED_PREFIX: Final = "plan status ignored: "
#: A revise-turn dispute cw did not record (#4254): unlisted, duplicate or
#: blank.
PLAN_DISPUTE_IGNORED_PREFIX: Final = "plan dispute ignored: "
#: A reviewer ``resolved`` on a decision with no attributable operator answer,
#: recorded as ``open`` instead (#4256):
#: ``<prefix>Plan Reviewer <id> reason=no_attributable_answer``.
PLAN_DECISION_UNATTRIBUTED_PREFIX: Final = "plan decision answer unattributed: "
#: A ledger decision park no turn authors, so none posted it (#4601):
#: ``<prefix><ordinal>``. Dispatch routing reads it to tell the orchestrator
#: which command prints the park.
DECISION_PARK_UNPOSTED_PREFIX: Final = "plan decision park not on the ticket: "
#: A Plan Reviewer MUST_FIX the rule classifier downgrades (#4246); it stops
#: gating only while the rule bar is on.
PLAN_RULE_DOWNGRADE_FRICTION_PREFIX: Final = "plan rule downgrade: "
#: The Claude-native Plan Reviewer's final message did not parse as a reviewer
#: document (a code fence, prose around the JSON, or the wrong shape).
PLAN_REVIEWER_OUTPUT_UNPARSED_PREFIX: Final = "plan reviewer output not parsed: "

#: A value a friction token may show as is; anything else renders ``other``.
_ID_SHAPE: Final = re.compile(r"[A-Za-z0-9.-]{1,16}")


def _shown(value: str | None) -> str:
    if value is None:
        return "none"
    return value if _ID_SHAPE.fullmatch(value) else "other"


def downgrade_token(assessment: PlanFindingAssessment) -> str:
    """The token for one rule-downgraded Plan Reviewer finding."""
    return (
        f"{PLAN_RULE_DOWNGRADE_FRICTION_PREFIX}{PLAN_REVIEWER} "
        f"finding={assessment.finding_index} check={_shown(assessment.check)} "
        f"rule={_shown(assessment.rule_id)} reason={assessment.reason} "
        f"{assessment.severity}->{assessment.effective_severity}"
    )


def unparsed_output_token(source: str) -> str:
    """The token for a reviewer message from *source* that did not parse."""
    return (
        f"{PLAN_REVIEWER_OUTPUT_UNPARSED_PREFIX}source={source}; the final message "
        "must be bare JSON, and --reviewer-output is the fallback only when the "
        "subagent record resolves nothing"
    )


__all__ = [
    "ADVISORY_UNUSABLE_PREFIX",
    "DECISION_PARK_UNPOSTED_PREFIX",
    "PLAN_DECISION_UNATTRIBUTED_PREFIX",
    "PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX",
    "PLAN_DISPUTE_IGNORED_PREFIX",
    "PLAN_LEDGER_CONTEXT_UNAVAILABLE_PREFIX",
    "PLAN_LEDGER_NOT_RECORDED_PREFIX",
    "PLAN_REVIEWER_OUTPUT_UNPARSED_PREFIX",
    "PLAN_RULE_DOWNGRADE_FRICTION_PREFIX",
    "PLAN_STATION_WRITE_RESTORED_PREFIX",
    "PLAN_STATUS_IGNORED_PREFIX",
    "downgrade_token",
    "unparsed_output_token",
]
