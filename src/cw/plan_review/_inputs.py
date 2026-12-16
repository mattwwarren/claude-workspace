"""The ``cw dev-queue plan-ledger`` input files and the dispute filter (P8).

Every input model is strict, closed and frozen, and is parsed with
``model_validate_json``. :func:`kept_disputes` is the one dispute filter both
plan lanes apply before :func:`cw.plan_ledger.record_revision`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import BaseModel, ConfigDict, model_validator

from cw.dev_queue.plan_station_evidence import PLAN_REVIEWER
from cw.plan_review._friction import PLAN_DISPUTE_IGNORED_PREFIX

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import Self

_STRICT = ConfigDict(extra="forbid", strict=True, frozen=True)
_MUST_FIX = "MUST_FIX"


class Dispute(Protocol):
    """A planner's dispute of one asked finding id."""

    @property
    def id(self) -> str:
        """The disputed ledger finding id."""
        ...

    @property
    def evidence(self) -> str:
        """Why the planner holds the finding is wrong."""
        ...


class PlanDispute(BaseModel):
    """One dispute the parent transcribed from the Plan agent's reply."""

    model_config = _STRICT

    id: str
    evidence: str


class RevisionDisputes(BaseModel):
    """The ``revise --disputes`` file: ``{"disputes": [{"id", "evidence"}]}``."""

    model_config = _STRICT

    disputes: list[PlanDispute]


class SoundnessFinding(BaseModel):
    """One Plan Soundness Reviewer finding, as the parent transcribed it."""

    model_config = _STRICT

    summary: str
    consequence: str
    suggested_fix: str


class SoundnessInput(BaseModel):
    """The ``record --station soundness --soundness-findings`` file."""

    model_config = _STRICT

    verdict: Literal["NO_ISSUES", "RISK", "MUST_FIX"]
    findings: list[SoundnessFinding]

    @model_validator(mode="after")
    def _must_fix_has_findings(self) -> Self:
        if self.verdict == _MUST_FIX and not self.findings:
            msg = "a MUST_FIX verdict needs at least one finding"
            raise ValueError(msg)
        return self


def kept_disputes(
    asked_ids: Sequence[str], disputes: Sequence[Dispute]
) -> tuple[dict[str, str], list[str]]:
    """The first non-blank dispute per asked id, and a token per one dropped.

    An unlisted, duplicate or blank dispute yields
    ``plan dispute ignored: Plan Reviewer reason=<unlisted|duplicate|blank>``.
    """
    asked = set(asked_ids)
    kept: dict[str, str] = {}
    tokens: list[str] = []
    for dispute in disputes:
        if dispute.id not in asked:
            reason = "unlisted"
        elif dispute.id in kept:
            reason = "duplicate"
        elif not dispute.evidence.strip():
            reason = "blank"
        else:
            kept[dispute.id] = dispute.evidence
            continue
        tokens.append(f"{PLAN_DISPUTE_IGNORED_PREFIX}{PLAN_REVIEWER} reason={reason}")
    return kept, tokens


__all__ = [
    "Dispute",
    "PlanDispute",
    "RevisionDisputes",
    "SoundnessFinding",
    "SoundnessInput",
    "kept_disputes",
]
