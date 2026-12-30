"""CW-owned review state, independent of the engine's summary schema."""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from cw.models.review_engine_summary import (
    ENGINE_HEAD_SHA_RE,
    EngineCounts,
    EngineFinding,
    ReviewEngineSummary,
)

EngineReviewMode = Literal["full", "delta"]
FindingDisposition = Literal["fixed", "deferred", "settled", "open"]


class BasisFullReason(StrEnum):
    """Why a round's basis is a full review (RFC 0022 R6).

    The closed vocabulary the built-in roster's ``cw review converge basis``
    emits, plus two the codex lane records in-process (#4114) that the CLI
    never emits: ``LOOP_REENTRY`` and ``LOOP_BASELINE_MISMATCH``.
    ``EngineRoundBasis.full_reason`` stays ``str | None``, so ledgers carrying
    other strings still load.
    """

    FIRST_ROUND = "first_round"
    LEDGER_RESET = "ledger_reset"
    MISSING_LEDGER = "missing_ledger"
    LEDGER_UNREADABLE = "ledger_unreadable"
    PRIOR_ROUND_INCOMPLETE = "prior_round_incomplete"
    PRIOR_HEAD_NOT_ANCESTOR = "prior_head_not_ancestor"
    PRIOR_HEAD_UNVERIFIABLE = "prior_head_unverifiable"
    SAME_HEAD = "same_head"
    BASE_CHANGED = "base_changed"
    BACKEND_CHANGED = "backend_changed"
    ENGINE_CHANGED = "engine_changed"
    NOT_A_LOOP_ROUND = "not_a_loop_round"
    LOOP_REENTRY = "loop_reentry"
    LOOP_BASELINE_MISMATCH = "loop_baseline_mismatch"


class EngineRoundBasis(BaseModel):
    """The inputs and reason for a full or delta review.

    ``diff_base`` (#4112) is the review diff base the basis was derived against.
    The engine never sets it (its diff base lives on ``EngineRoundRecord``), so
    engine dumps stay byte-identical; a built-in round echoes it so the next
    round can detect a base change.
    """

    model_config = ConfigDict(frozen=True)

    mode: EngineReviewMode
    full_reason: str | None = None
    prior_head: str | None = Field(default=None, pattern=ENGINE_HEAD_SHA_RE)
    prior_round: int | None = Field(default=None, ge=1)
    diff_base: str | None = Field(default=None, exclude_if=lambda v: v is None)


class EngineRoundRecord(BaseModel):
    """The validated output needed to prepare a subsequent engine review."""

    model_config = ConfigDict(frozen=True)

    basis: EngineRoundBasis
    diff_base: str = Field(pattern=ENGINE_HEAD_SHA_RE)
    skill: str
    skill_tree: str
    acceptance_ids: list[str]
    findings: list[EngineFinding]
    reusable: bool = True
    unchanged_settled: list[str] = Field(default_factory=list)
    suppressed_echoes: list[str] = Field(default_factory=list)
    summary_sha256: str = ""


class PriorEngineFinding(BaseModel):
    """A finding as last reported, with its current ledger disposition."""

    finding: EngineFinding
    disposition: FindingDisposition
    last_seen_head: str = Field(pattern=ENGINE_HEAD_SHA_RE)
    unchanged_line: int | None = None


class EngineRoundInput(BaseModel):
    """The file cw writes before the engine runs."""

    head: str = Field(pattern=ENGINE_HEAD_SHA_RE)
    basis: EngineRoundBasis
    diff_base: str = Field(pattern=ENGINE_HEAD_SHA_RE)
    skill: str
    skill_tree: str
    acceptance_ids: list[str] = Field(default_factory=list)
    prior_findings: list[PriorEngineFinding] = Field(default_factory=list)


def summary_sha256(summary: ReviewEngineSummary) -> str:
    """Bind derived findings back to the exact validated summary."""
    return hashlib.sha256(summary.model_dump_json().encode("utf-8")).hexdigest()


def without_settled_echoes(
    summary: ReviewEngineSummary, fingerprints: set[str]
) -> ReviewEngineSummary:
    """Project the summary used by cw after dropping known unchanged echoes."""
    if not fingerprints:
        return summary
    findings = [f for f in summary.findings if f.fingerprint not in fingerprints]
    counts = EngineCounts.tally(findings)
    return summary.model_copy(
        update={
            "findings": findings,
            "counts": counts,
            "verdict": "FAIL" if counts.must_fix or counts.should_fix else "PASS",
        }
    )
