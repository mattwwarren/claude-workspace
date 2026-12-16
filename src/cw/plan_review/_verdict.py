"""The plan review verdict contract and the blocking-findings renderer (P8).

``cw dev-queue plan-ledger record`` prints a :class:`LedgerVerdict`; the
Claude-native stage doc keys its action table on ``action``. ``revise`` and
``close`` print a :class:`ReviseReceipt` and a :class:`CloseReceipt`. The
renderer writes the ``## Blocking Review Findings`` comment both lanes post;
the codex lane's byte output is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Self

from pydantic import BaseModel, ConfigDict, model_validator

from cw.dev_queue.plan_station_evidence import PLAN_REVIEWER
from cw.gh import BLOCKING_FINDINGS_HEADER
from cw.plan_review._next_action import NextAction

if TYPE_CHECKING:
    from collections.abc import Sequence

_FROZEN = ConfigDict(extra="forbid", frozen=True)


class Disposition(StrEnum):
    """The verdict the stage doc's action table keys on.

    The five exit values equal the ``blocker.reason`` strings;
    ``ambiguities_pending_resolution`` is the park status.
    """

    PROCEED = "proceed"
    REVISE = "revise"
    AMBIGUITIES_PENDING_RESOLUTION = "ambiguities_pending_resolution"
    PLAN_REVIEW_DEADLOCK = "plan_review_deadlock"
    PLAN_REVIEW_UNCONVERGED = "plan_review_unconverged"
    PLAN_UNSOUND = "plan_unsound"
    PLAN_UNREVIEWABLE = "plan_unreviewable"


class VerdictReason(StrEnum):
    """Why a verdict has its action; see :data:`LEGAL_REASONS`."""

    CLEAN = "clean"
    ADVISORY = "advisory"
    OPEN_GAPS = "open_gaps"
    OPEN_DECISIONS = "open_decisions"
    DEADLOCK = "deadlock"
    BUDGET_SPENT = "budget_spent"
    SOUNDNESS_MUST_FIX = "soundness_must_fix"
    INVALID_STATUSES = "invalid_statuses"
    REVIEWER_NOT_OK = "reviewer_not_ok"
    REVIEWER_OUTPUT_UNPARSEABLE = "reviewer_output_unparseable"


#: The only legal ``(action, reason)`` pairings.
LEGAL_REASONS: Final[dict[Disposition, frozenset[VerdictReason]]] = {
    Disposition.PROCEED: frozenset({VerdictReason.CLEAN, VerdictReason.ADVISORY}),
    Disposition.REVISE: frozenset({VerdictReason.OPEN_GAPS}),
    Disposition.AMBIGUITIES_PENDING_RESOLUTION: frozenset(
        {VerdictReason.OPEN_DECISIONS}
    ),
    Disposition.PLAN_REVIEW_DEADLOCK: frozenset({VerdictReason.DEADLOCK}),
    Disposition.PLAN_REVIEW_UNCONVERGED: frozenset({VerdictReason.BUDGET_SPENT}),
    Disposition.PLAN_UNSOUND: frozenset({VerdictReason.SOUNDNESS_MUST_FIX}),
    Disposition.PLAN_UNREVIEWABLE: frozenset(
        {
            VerdictReason.INVALID_STATUSES,
            VerdictReason.REVIEWER_NOT_OK,
            VerdictReason.REVIEWER_OUTPUT_UNPARSEABLE,
        }
    ),
}

_DISPOSITIONS: Final = {
    NextAction.PROCEED: (Disposition.PROCEED, VerdictReason.CLEAN),
    NextAction.REVISE: (Disposition.REVISE, VerdictReason.OPEN_GAPS),
    NextAction.DECISION_PARK: (
        Disposition.AMBIGUITIES_PENDING_RESOLUTION,
        VerdictReason.OPEN_DECISIONS,
    ),
    NextAction.DEADLOCK: (Disposition.PLAN_REVIEW_DEADLOCK, VerdictReason.DEADLOCK),
    NextAction.UNCONVERGED: (
        Disposition.PLAN_REVIEW_UNCONVERGED,
        VerdictReason.BUDGET_SPENT,
    ),
}


def disposition_of(action: NextAction) -> Disposition:
    """The verdict disposition of a state-machine *action*."""
    return _DISPOSITIONS[action][0]


def reason_of(action: NextAction) -> VerdictReason:
    """The verdict reason of a state-machine *action* on a binding review."""
    return _DISPOSITIONS[action][1]


class DecisionItem(BaseModel):
    """One decision park item; item ``n`` is the park's ``finding_ids[n-1]``."""

    model_config = _FROZEN

    question: str
    plan_assumption: str
    alternatives: list[str]
    why_it_matters: str
    ticket_evidence: str


class LedgerVerdict(BaseModel):
    """What ``cw dev-queue plan-ledger record`` decided, in field order."""

    model_config = _FROZEN

    action: Disposition
    reason: VerdictReason
    ids: list[str] = []
    asked_ids: list[str] = []
    friction: list[str] = []
    decision_items: list[DecisionItem] = []
    decision_item_ids: list[str] = []
    park_ordinal: int | None = None
    park_heading: str | None = None
    marker: str = ""
    comment: str = ""
    details: str = ""
    open_findings: list[str] = []
    round: int = 0
    revisions_used: int = 0

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.reason not in LEGAL_REASONS[self.action]:
            msg = f"reason {self.reason} is not legal for action {self.action}"
            raise ValueError(msg)
        parked = self.action is Disposition.AMBIGUITIES_PENDING_RESOLUTION
        park_fields = (
            self.decision_items,
            self.decision_item_ids,
            self.park_ordinal,
            self.park_heading,
        )
        if not parked and any(value not in ([], None) for value in park_fields):
            msg = f"park fields are set on a {self.action} verdict"
            raise ValueError(msg)
        if self.comment.startswith(BLOCKING_FINDINGS_HEADER):
            msg = "comment must not carry the blocking-findings header"
            raise ValueError(msg)
        return self


class ReviseReceipt(BaseModel):
    """What ``cw dev-queue plan-ledger revise`` recorded."""

    model_config = _FROZEN

    asked_ids: list[str]
    disputed_ids: list[str]
    friction: list[str]
    revisions_used: int


class CloseReceipt(BaseModel):
    """What ``cw dev-queue plan-ledger close`` did."""

    model_config = _FROZEN

    completed: bool


@dataclass(frozen=True)
class BlockingSection:
    """One station's ``### <role> — MUST_FIX`` section and its decisions."""

    role: str
    must_fix: tuple[str, ...]
    decision_section: str = ""


def _joined(parts: Sequence[str]) -> str:
    return "\n\n".join(parts) + "\n"


def render_blocking_sections(sections: Sequence[BlockingSection]) -> str:
    """The blocking-findings comment body (no header line).

    A section's open decisions (#4254) follow it as their own paragraph.
    """
    parts: list[str] = []
    for section in sections:
        parts.append(f"### {section.role} — MUST_FIX\n\n" + "\n".join(section.must_fix))
        if section.decision_section:
            parts.append(section.decision_section)
    return _joined(parts)


def render_blocking_comment(sections: Sequence[BlockingSection]) -> str:
    """The #1815 ``## Blocking Review Findings`` comment: header, blank, body."""
    return f"{BLOCKING_FINDINGS_HEADER}\n\n{render_blocking_sections(sections)}"


def render_deadlock_sections(
    resolve_command: str, entries: Sequence[str], decision_section: str
) -> str:
    """The deadlock comment body (no header line)."""
    parts = [
        f"### {PLAN_REVIEWER} — deadlock",
        f"Release it with: {resolve_command}",
        *entries,
    ]
    if decision_section:
        parts.append(decision_section)
    return _joined(parts)


def render_deadlock_comment(
    resolve_command: str, entries: Sequence[str], decision_section: str
) -> str:
    """The ``## Blocking Review Findings`` comment of a deadlock park."""
    body = render_deadlock_sections(resolve_command, entries, decision_section)
    return f"{BLOCKING_FINDINGS_HEADER}\n\n{body}"


__all__ = [
    "LEGAL_REASONS",
    "BlockingSection",
    "CloseReceipt",
    "DecisionItem",
    "Disposition",
    "LedgerVerdict",
    "ReviseReceipt",
    "VerdictReason",
    "disposition_of",
    "reason_of",
    "render_blocking_comment",
    "render_blocking_sections",
    "render_deadlock_comment",
    "render_deadlock_sections",
]
