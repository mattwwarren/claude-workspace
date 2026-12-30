"""The codex Plan Reviewer station's own output schema and parser (#4246).

The Plan Reviewer answers with :class:`PlanReviewerDocument`: the shared
reviewer document plus five plan-only finding fields (``check``,
``category``, ``rule_id``, ``rule_evidence`` and ``kind``). It is a standalone
wire model, not a :class:`~cw.review_findings.Finding` subclass, so the shared
schema every other reviewer answers with is unchanged.

:func:`parse_plan_reviewer_output` strips the plan-only keys, hands the rest
to the shared :func:`~cw.review_findings.parse_reviewer_document`, and
returns a :class:`PlanStationDocument`: a ``ReviewerFindingsDocument`` (so
every consumer of a station document works unchanged) that also carries the
plan fields of each surviving finding, index-aligned with ``findings``.

The plan-only fields are typed ``object`` so parsing never rejects a finding
over them; :func:`cw.plan_review._plan_assess.assess_finding` is the one place
that normalizes them.
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Final

from pydantic import BaseModel, Field, ValidationError, WithJsonSchema

from cw.openai_strict_schema import to_openai_strict_schema
from cw.plan_ledger._models import FindingStatus
from cw.plan_review._plan_rules import PLAN_CHECKS
from cw.plan_review._post_report import PostReportFields, split_post_report
from cw.review_findings import (
    Confidence,
    Finding,
    RejectedFinding,
    ReviewerFindingsDocument,
    ReviewerHealthStatus,
    Severity,
    parse_reviewer_document,
)

#: The finding keys only the Plan Reviewer's schema has.
PLAN_ONLY_KEYS: Final = (
    "check",
    "category",
    "rule_id",
    "rule_evidence",
    "kind",
    "cause",
)

#: The statuses a Plan Reviewer may give a ledger id (#4254).
PLAN_STATUS_VALUES: Final = tuple(status.value for status in FindingStatus)

_STATUSES_KEY: Final = "statuses"

#: The categories a Plan Reviewer finding may declare.
PLAN_CATEGORIES: Final = ("Citation", "Format-Only", "Other")

#: The kinds a Plan Reviewer finding may declare (R7).
PLAN_KINDS: Final = ("gap", "decision")


class PlanFinding(BaseModel):
    """One Plan Reviewer finding: the shared fields plus the plan-only ones."""

    severity: Severity
    file: str
    line_start: int | None = None
    line_end: int | None = None
    summary: str
    consequence: str
    suggested_fix: str
    evidence: str
    confidence: Confidence
    check: Annotated[
        object, WithJsonSchema({"type": "string", "enum": list(PLAN_CHECKS)})
    ]
    category: Annotated[
        object, WithJsonSchema({"type": "string", "enum": list(PLAN_CATEGORIES)})
    ]
    rule_id: Annotated[
        object, WithJsonSchema({"anyOf": [{"type": "string"}, {"type": "null"}]})
    ]
    rule_evidence: Annotated[object, WithJsonSchema({"type": "string"})]
    kind: Annotated[
        object, WithJsonSchema({"type": "string", "enum": list(PLAN_KINDS)})
    ]
    cause: Annotated[
        object, WithJsonSchema({"anyOf": [{"type": "string"}, {"type": "null"}]})
    ] = None


class PlanStatusEntry(BaseModel):
    """One ledger id's status in a Plan Reviewer review (#4254)."""

    id: str
    status: Annotated[
        str, WithJsonSchema({"type": "string", "enum": list(PLAN_STATUS_VALUES)})
    ]
    cause: str | None = None


class PlanReviewerDocument(PostReportFields):
    """The Plan Reviewer's wire document; used only to generate its schema."""

    reviewer_role: str
    status: ReviewerHealthStatus
    detail: str = ""
    findings: list[PlanFinding] = Field(default_factory=list)
    statuses: list[PlanStatusEntry] = Field(default_factory=list)


class PlanStationDocument(PostReportFields, ReviewerFindingsDocument):
    """A parsed Plan Reviewer document: ``plan_findings[i]`` is ``findings[i]``."""

    plan_findings: list[PlanFinding] = Field(default_factory=list)
    statuses: list[PlanStatusEntry] = Field(default_factory=list)


#: The strict ``--output-schema`` the Plan Reviewer station answers with.
PLAN_REVIEWER_OUTPUT_SCHEMA: Final[dict[str, Any]] = to_openai_strict_schema(
    PlanReviewerDocument.model_json_schema()
)


def _stripped(item: object) -> object:
    if not isinstance(item, dict):
        return item
    return {key: value for key, value in item.items() if key not in PLAN_ONLY_KEYS}


def _plan_finding(item: object) -> PlanFinding | None:
    """*item* as a :class:`PlanFinding`, or ``None`` when its shared part fails.

    The predicate is the shared rescue's own (``Finding.model_validate`` of
    the stripped item), so the survivors line up with the document's
    ``findings`` one to one.
    """
    if not isinstance(item, dict):
        return None
    try:
        finding = Finding.model_validate(_stripped(item))
    except ValidationError:
        return None
    plan_values = {key: item.get(key) for key in PLAN_ONLY_KEYS}
    return PlanFinding.model_validate(
        {
            "severity": finding.severity,
            "file": finding.file,
            "line_start": finding.line_start,
            "line_end": finding.line_end,
            "summary": finding.summary,
            "consequence": finding.consequence,
            "suggested_fix": finding.suggested_fix,
            "evidence": finding.evidence,
            "confidence": finding.confidence,
            **plan_values,
        }
    )


def parse_plan_reviewer_output(
    content: str | None,
) -> tuple[ReviewerFindingsDocument, list[RejectedFinding]] | None:
    """Parse the Plan Reviewer's ``-o`` output, failing closed to ``None``.

    Same contract as the shared ``_parse_reviewer_document``: ``None`` for no
    output, undecodable JSON or a structural failure; otherwise the document
    (a :class:`PlanStationDocument`) and the rescued-out rejects.
    """
    if content is None:
        return None
    try:
        payload = json.loads(content)
        statuses = _statuses(payload)
        if statuses is None:
            return None
        report = PostReportFields()
        if isinstance(payload, dict):
            payload, report = split_post_report(payload)
            payload.pop(_STATUSES_KEY, None)
        raw = payload.get("findings") if isinstance(payload, dict) else None
        if not isinstance(raw, list):
            # Not walked, as in the shared rescue: a null ``findings`` is
            # normalized to [] there, and any other shape fails it.
            document, rejected = parse_reviewer_document(payload)
            return _station(document, [], statuses, report), rejected
        reduced = {**payload, "findings": [_stripped(item) for item in raw]}
        document, rejected = parse_reviewer_document(reduced)
    except ValueError:
        return None
    plan_findings = [
        finding for finding in map(_plan_finding, raw) if finding is not None
    ]
    return _station(document, plan_findings, statuses, report), rejected


def _statuses(payload: object) -> list[PlanStatusEntry] | None:
    """The document's statuses: ``[]`` when absent or null, ``None`` when not a list.

    An invalid entry raises :class:`ValidationError` (a ``ValueError``).
    """
    raw = payload.get(_STATUSES_KEY) if isinstance(payload, dict) else None
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    return [PlanStatusEntry.model_validate(entry) for entry in raw]


def _station(
    document: ReviewerFindingsDocument,
    plan_findings: list[PlanFinding],
    statuses: list[PlanStatusEntry],
    report: PostReportFields,
) -> PlanStationDocument:
    # dict(document) hands the validated Finding instances over as they are,
    # so the shared after-validators do not run a second time.
    return PlanStationDocument(
        **dict(document),
        **dict(report),
        plan_findings=plan_findings,
        statuses=statuses,
    )


__all__ = [
    "PLAN_CATEGORIES",
    "PLAN_KINDS",
    "PLAN_ONLY_KEYS",
    "PLAN_REVIEWER_OUTPUT_SCHEMA",
    "PLAN_STATUS_VALUES",
    "PlanFinding",
    "PlanReviewerDocument",
    "PlanStationDocument",
    "PlanStatusEntry",
    "parse_plan_reviewer_output",
]
