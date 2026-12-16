"""The one normalization boundary for Plan Reviewer findings (#4246, R3).

:func:`assess_finding` is the only place that decides a Plan Reviewer
finding's *effective* severity. In P2 that severity is recorded only: gating,
finding lines, the revision prompt and every comment keep the original
severity. A ``MUST_FIX`` that names no rule, an unknown rule, a rule from
another check, or no usable ``rule_evidence`` would become ``SHOULD_FIX``.

Nothing here raises on a model-supplied value: every plan-only field arrives
typed ``object`` and is normalized by :func:`_token`.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from cw.plan_review._plan_rules import ABSENCE_RULE_IDS, PLAN_RULES
from cw.plan_review._plan_schema import PlanStationDocument

if TYPE_CHECKING:
    from cw.plan_review._plan_schema import PlanFinding
    from cw.review_findings import ReviewerFindingsDocument, Severity

#: The shortest ``rule_evidence`` (stripped) that counts as evidence.
MIN_RULE_EVIDENCE_CHARS: Final = 20
#: The shortest run of the evidence that must occur verbatim in the plan.
MIN_EVIDENCE_QUOTE_CHARS: Final = 12

AssessmentReason = Literal[
    "ok",
    "missing",
    "unknown",
    "wrong_check",
    "no_evidence",
    "exempt_citation",
    "exempt_soundness",
    "not_must_fix",
]
FindingKind = Literal["gap", "decision"]

_MUST_FIX: Final = "MUST_FIX"
_SHOULD_FIX: Final = "SHOULD_FIX"
_CITATION_CHECK: Final = "5"
_CITATION_CATEGORY: Final = "Citation"
_FIRST_CHECK: Final = "1"
#: The reasons that would downgrade a MUST_FIX.
_DOWNGRADE_REASONS: Final[frozenset[AssessmentReason]] = frozenset(
    {"missing", "unknown", "wrong_check", "no_evidence"}
)


@dataclass(frozen=True)
class PlanFindingAssessment:
    """One Plan Reviewer finding's classification (record-only in P2)."""

    severity: Severity
    effective_severity: Severity
    reason: AssessmentReason
    check: str | None
    category: str | None
    rule_id: str | None
    kind: FindingKind
    finding_index: int = 0

    @property
    def downgraded(self) -> bool:
        """True when the effective severity differs from the original."""
        return self.effective_severity != self.severity


def _token(value: object) -> str | None:
    """*value* stripped; ``None`` for a non-string or a blank one."""
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _quotes_plan(evidence: str, plan_text: str) -> bool:
    """True when some 12-char window of *evidence* occurs in *plan_text*."""
    quote = _normalized(evidence)
    plan = _normalized(plan_text)
    width = MIN_EVIDENCE_QUOTE_CHARS
    return any(
        quote[start : start + width] in plan for start in range(len(quote) - width + 1)
    )


def _has_evidence(rule_id: str, evidence: str | None, plan_text: str) -> bool:
    if evidence is None or len(evidence) < MIN_RULE_EVIDENCE_CHARS:
        return False
    return rule_id in ABSENCE_RULE_IDS or _quotes_plan(evidence, plan_text)


def _exemption(
    severity: str, check: str | None, category: str | None
) -> AssessmentReason | None:
    if severity != _MUST_FIX:
        return "not_must_fix"
    if check == _CITATION_CHECK or (
        check == _FIRST_CHECK and category == _CITATION_CATEGORY
    ):
        return "exempt_citation"
    return None


def _rule_reason(
    rule_id: str | None, check: str | None, evidence: str | None, plan_text: str
) -> AssessmentReason:
    if rule_id is None:
        return "missing"
    rule = PLAN_RULES.get(rule_id)
    if rule is None:
        return "unknown"
    if rule.check != check:
        return "wrong_check"
    if not _has_evidence(rule_id, evidence, plan_text):
        return "no_evidence"
    return "ok"


def assess_finding(finding: PlanFinding, plan_text: str) -> PlanFindingAssessment:
    """Classify *finding* against the closed rule list and *plan_text*."""
    check = _token(finding.check)
    category = _token(finding.category)
    rule_id = _token(finding.rule_id)
    kind: FindingKind = "decision" if _token(finding.kind) == "decision" else "gap"
    reason = _exemption(finding.severity, check, category) or _rule_reason(
        rule_id, check, _token(finding.rule_evidence), plan_text
    )
    effective = _SHOULD_FIX if reason in _DOWNGRADE_REASONS else finding.severity
    return PlanFindingAssessment(
        severity=finding.severity,
        effective_severity=effective,
        reason=reason,
        check=check,
        category=category,
        rule_id=rule_id,
        kind=kind,
    )


def assess_document(
    document: ReviewerFindingsDocument, plan_text: str
) -> tuple[PlanFindingAssessment, ...]:
    """Every plan finding of *document*, assessed; ``()`` for any other document.

    Only a :class:`PlanStationDocument` carries plan findings, so the Plan
    Soundness station's documents are never classified.
    """
    if not isinstance(document, PlanStationDocument):
        return ()
    return tuple(
        dataclasses.replace(assess_finding(finding, plan_text), finding_index=index)
        for index, finding in enumerate(document.plan_findings)
    )


__all__ = [
    "MIN_EVIDENCE_QUOTE_CHARS",
    "MIN_RULE_EVIDENCE_CHARS",
    "AssessmentReason",
    "FindingKind",
    "PlanFindingAssessment",
    "assess_document",
    "assess_finding",
]
