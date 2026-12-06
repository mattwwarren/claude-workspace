"""CW-owned review state, independent of the engine's summary schema."""

from __future__ import annotations

import hashlib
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


class EngineRoundBasis(BaseModel):
    """The inputs and reason for a full or delta engine review."""

    model_config = ConfigDict(frozen=True)

    mode: EngineReviewMode
    full_reason: str | None = None
    prior_head: str | None = Field(default=None, pattern=ENGINE_HEAD_SHA_RE)
    prior_round: int | None = Field(default=None, ge=1)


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
