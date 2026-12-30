"""The Plan Soundness station's own output schema and parser (RFC 0024 D-P7, #4250).

The Soundness reviewer answers with a verdict and, when degraded, a typed list
of causes. The waiver (:mod:`cw.codex_plan._soundness_waiver`) reads both; no
other consumer does. :class:`PlanSoundnessDocument` is the shared
:class:`~cw.review_findings.ReviewerFindingsDocument` plus those two keys, so
every consumer of a station document works unchanged.

A bad typed field never fails the parse: it only removes eligibility for the
waiver, so an ``ok`` document behaves as it does without these keys.
"""

from __future__ import annotations

import json
from typing import Any, Final, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from cw.openai_strict_schema import to_openai_strict_schema
from cw.plan_review._post_report import PostReportFields, split_post_report
from cw.review_findings import (
    Finding,
    RejectedFinding,
    ReviewerFindingsDocument,
    ReviewerHealthStatus,
    parse_reviewer_document,
)

SoundnessVerdict = Literal["MUST_FIX", "RISK", "NO_ISSUES"]
DegradedCauseKind = Literal["missing_document", "other"]

_VERDICT: Final[TypeAdapter[SoundnessVerdict]] = TypeAdapter(SoundnessVerdict)


class DegradedCause(BaseModel):
    """One reason a Soundness reviewer degraded: a kind and a repo-relative path."""

    kind: DegradedCauseKind
    document: str


class PlanSoundnessWireDocument(PostReportFields):
    """The Soundness wire document; used only to generate its schema."""

    reviewer_role: str
    status: ReviewerHealthStatus
    verdict: SoundnessVerdict
    detail: str = ""
    degraded_causes: list[DegradedCause]
    findings: list[Finding] = Field(default_factory=list)


class PlanSoundnessDocument(PostReportFields, ReviewerFindingsDocument):
    """A parsed Soundness document: the shared fields, plus its typed verdict.

    ``verdict`` and ``degraded_causes`` are ``None`` when the model's value was
    absent or malformed; ``None`` never waives.
    """

    verdict: SoundnessVerdict | None = None
    degraded_causes: tuple[DegradedCause, ...] | None = None


#: The strict ``--output-schema`` the Plan Soundness station answers with.
PLAN_SOUNDNESS_OUTPUT_SCHEMA: Final[dict[str, Any]] = to_openai_strict_schema(
    PlanSoundnessWireDocument.model_json_schema()
)

_CAUSES: Final = TypeAdapter(tuple[DegradedCause, ...])


def _verdict(payload: dict[str, Any]) -> SoundnessVerdict | None:
    try:
        verdict: SoundnessVerdict = _VERDICT.validate_python(payload.get("verdict"))
    except ValidationError:
        return None
    return verdict


def _causes(payload: dict[str, Any]) -> tuple[DegradedCause, ...] | None:
    raw = payload.get("degraded_causes")
    if not isinstance(raw, list):
        return None
    try:
        return _CAUSES.validate_python(raw)
    except ValidationError:
        return None


def parse_plan_soundness_output(
    content: str | None,
) -> tuple[ReviewerFindingsDocument, list[RejectedFinding]] | None:
    """Parse the Soundness station's ``-o`` output, failing closed to ``None``.

    Same contract as the shared ``_parse_reviewer_document``: ``None`` for no
    output, undecodable JSON or a structural failure; otherwise the document
    (a :class:`PlanSoundnessDocument`) and the rescued-out rejects.
    """
    if content is None:
        return None
    try:
        payload = json.loads(content)
        if not isinstance(payload, dict):
            return None
        payload, report = split_post_report(payload)
        document, rejected = parse_reviewer_document(payload)
    except ValueError:
        return None
    typed = PlanSoundnessDocument(
        **dict(document),
        **dict(report),
        verdict=_verdict(payload),
        degraded_causes=_causes(payload),
    )
    return typed, rejected


__all__ = [
    "PLAN_SOUNDNESS_OUTPUT_SCHEMA",
    "DegradedCause",
    "DegradedCauseKind",
    "PlanSoundnessDocument",
    "PlanSoundnessWireDocument",
    "SoundnessVerdict",
    "parse_plan_soundness_output",
]
