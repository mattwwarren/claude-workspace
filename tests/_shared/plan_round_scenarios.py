"""One plan-review scenario table both plan lanes run (RFC 0024 P8, R10).

Each :class:`RoundScenario` is a list of binding review rounds and the end
state both lanes must reach: the codex lane drives ``run_codex_plan_stage``
through ``tests/_shared/plan_round_harness.py``, the Claude-native lane drives
``cw dev-queue plan-ledger`` through ``CliRunner``. The reviewer replies are
the same builders on both lanes (``reviewer_reply`` reads the ledger ids from
the prompt or the ``context`` output it answers).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from cw.codex_plan._stations import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from tests._shared.plan_round_harness import (
    MUST_FIX,
    PLAN,
    REVISED,
    clean,
    elsewhere,
    gap_and_decision,
    must_fix,
    must_fix_in_summary,
    open_reply,
    take,
)
from tests._shared.review_builders import reviewer_reply

if TYPE_CHECKING:
    from cw.codex_runner import CodexRunResult
    from tests._tool_fakes import CodexReply

#: Round reply kinds.
MUST_FIX_REPLY: Final = "must_fix"
SUMMARY_MUST_FIX_REPLY: Final = "summary_must_fix"
OPEN_REPLY: Final = "open"
CLEAN_REPLY: Final = "clean"
DECISION_REPLY: Final = "decision"
MIXED_REPLY: Final = "mixed"
INVALID_REPLY: Final = "invalid"
SOUNDNESS_MUST_FIX: Final = "soundness_must_fix"

PROCEED: Final = "proceed"
PARK: Final = "ambiguities_pending_resolution"


@dataclass(frozen=True)
class Round:
    """One binding review: the reply, the plan it reviews, a dispute after it."""

    reply_kind: str
    plan_take: str
    statuses: str = "open"
    dispute: str | None = None


@dataclass(frozen=True)
class RoundScenario:
    """A run of rounds and the end state both lanes reach."""

    name: str
    rounds: tuple[Round, ...]
    expected_action: str
    expected_revisions: int
    expected_park_ordinal: int | None = None
    expected_error_kind: str | None = None
    expected_deadlock: bool = False


def reviewer_reply_for(kind: str) -> CodexReply:
    """The Plan Reviewer reply of one round kind (the same on both lanes)."""
    replies: dict[str, CodexReply] = {
        MUST_FIX_REPLY: must_fix(),
        SUMMARY_MUST_FIX_REPLY: must_fix_in_summary(),
        OPEN_REPLY: open_reply(),
        CLEAN_REPLY: clean(),
        SOUNDNESS_MUST_FIX: clean(),
        DECISION_REPLY: reviewer_reply(
            default_status="open", severity=MUST_FIX, plan_fields={"kind": "decision"}
        ),
        MIXED_REPLY: gap_and_decision(),
        INVALID_REPLY: must_fix(),
    }
    return replies[kind]


def soundness_must_fix() -> CodexRunResult:
    """The Plan Soundness station's MUST_FIX reply (codex lane)."""
    return must_fix(PLAN_SOUNDNESS_REVIEWER)


SCENARIOS: Final = (
    RoundScenario(
        "deadlock_on_an_unchanged_section",
        (
            Round(SUMMARY_MUST_FIX_REPLY, PLAN),
            Round(OPEN_REPLY, REVISED),
            Round(OPEN_REPLY, elsewhere(REVISED)),
        ),
        "plan_review_deadlock",
        expected_revisions=2,
        expected_error_kind="plan_review_deadlock",
        expected_deadlock=True,
    ),
    RoundScenario(
        "dispute_held_twice",
        (
            Round(MUST_FIX_REPLY, PLAN, dispute="round one evidence"),
            Round(OPEN_REPLY, take(1), dispute="round two evidence"),
            Round(OPEN_REPLY, take(2)),
        ),
        "plan_review_deadlock",
        expected_revisions=2,
        expected_error_kind="plan_review_deadlock",
        expected_deadlock=True,
    ),
    RoundScenario(
        "unconverged_at_three_revisions",
        (
            Round(MUST_FIX_REPLY, PLAN),
            Round(OPEN_REPLY, take(0)),
            Round(OPEN_REPLY, take(1)),
            Round(OPEN_REPLY, take(2)),
        ),
        "plan_review_unconverged",
        expected_revisions=3,
        expected_error_kind="plan_review_unconverged",
    ),
    RoundScenario(
        "success_in_round_three",
        (
            Round(MUST_FIX_REPLY, PLAN),
            Round(OPEN_REPLY, take(0)),
            Round(OPEN_REPLY, take(1)),
            Round(CLEAN_REPLY, take(2)),
        ),
        PROCEED,
        expected_revisions=3,
    ),
    RoundScenario(
        "decision_only_park",
        (Round(DECISION_REPLY, PLAN),),
        PARK,
        expected_revisions=0,
        expected_park_ordinal=1,
    ),
    RoundScenario(
        "mixed_park",
        (Round(MIXED_REPLY, PLAN),),
        PARK,
        expected_revisions=0,
        expected_park_ordinal=1,
    ),
    RoundScenario(
        "soundness_must_fix_first",
        (Round(SOUNDNESS_MUST_FIX, PLAN),),
        "plan_unsound",
        expected_revisions=0,
        expected_error_kind="plan_unsound",
    ),
    RoundScenario(
        "soundness_must_fix_after_a_revision",
        (Round(MUST_FIX_REPLY, PLAN), Round(SOUNDNESS_MUST_FIX, take(0))),
        "plan_unsound",
        expected_revisions=1,
        expected_error_kind="plan_revision_failed",
    ),
    RoundScenario(
        "invalid_statuses",
        (Round(MUST_FIX_REPLY, PLAN), Round(INVALID_REPLY, take(0))),
        "plan_unreviewable",
        expected_revisions=1,
        expected_error_kind="plan_unreviewable",
    ),
)

#: The scenario ids, for ``pytest.mark.parametrize``.
SCENARIO_IDS: Final = tuple(scenario.name for scenario in SCENARIOS)

__all__ = [
    "PARK",
    "PLAN_REVIEWER",
    "PROCEED",
    "SCENARIOS",
    "SCENARIO_IDS",
    "SOUNDNESS_MUST_FIX",
    "Round",
    "RoundScenario",
    "reviewer_reply_for",
    "soundness_must_fix",
]
