"""What the plan stations record, never gate on (#4246, R4/R5).

Two records: one friction token per station's agent spec (its source and a
short sha256), and one per Plan Reviewer ``MUST_FIX`` that
:func:`~cw.codex_plan._plan_assess.assess_finding` would downgrade. Both are
record-only: no token's presence changes a block, a finding line or a comment.
The third kind, a waiver token (#4250), records a gate outcome: it names an
optional document the Soundness station was allowed to find missing. A
friction token carries only cw-shaped values, never free model text.

The Plan Reviewer station also writes a classification sidecar beside its
persisted role document, under the session's diagnostics bundle dir. Writing
it never raises.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw.atomic import atomic_write_text
from cw.codex_plan._plan_assess import assess_document
from cw.codex_plan._plan_rules import PLAN_RULE_LIST_VERSION
from cw.codex_review import PLAN_REVIEWER_ROLE, _persist_codex_role_document
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.review_engine.constants import role_slug

if TYPE_CHECKING:
    from collections.abc import Iterable

    from cw.codex_plan._plan_assess import PlanFindingAssessment
    from cw.executor_diagnostics import ExecutorName
    from cw.review_findings import AgentSpecSource, ReviewerFindingsDocument

_log = logging.getLogger(__name__)

PLAN_SPEC_FRICTION_PREFIX: Final = "plan spec: "
PLAN_RULE_DOWNGRADE_FRICTION_PREFIX: Final = "plan rule downgrade (record-only): "
#: A waiver token records a gate outcome (a degraded Soundness station passed on
#: a confirmed-missing optional document), unlike the record-only tokens above.
PLAN_SOUNDNESS_WAIVER_FRICTION_PREFIX: Final = (
    "plan soundness degraded passed (optional document missing): "
)

#: The sidecar's own shape version.
SIDECAR_SCHEMA_VERSION: Final = 1
#: Hex digits of a spec hash a friction token shows.
_SHORT_SHA: Final = 12
#: A value a friction token may show as is; anything else renders ``other``.
_ID_SHAPE: Final = re.compile(r"[A-Za-z0-9.-]{1,16}")


@dataclass(frozen=True)
class SpecRecord:
    """One station's agent spec: where it resolved from and its sha256."""

    role: str
    source: AgentSpecSource
    sha256: str


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def spec_record(role: str, text: str, source: AgentSpecSource) -> SpecRecord:
    """The :class:`SpecRecord` for *role*'s resolved spec *text*."""
    return SpecRecord(role=role, source=source, sha256=_sha256(text))


def _shown(value: str | None) -> str:
    if value is None:
        return "none"
    return value if _ID_SHAPE.fullmatch(value) else "other"


def _spec_token(record: SpecRecord) -> str:
    return (
        f"{PLAN_SPEC_FRICTION_PREFIX}{record.role} source={record.source} "
        f"sha256={record.sha256[:_SHORT_SHA]}"
    )


def _downgrade_token(assessment: PlanFindingAssessment) -> str:
    return (
        f"{PLAN_RULE_DOWNGRADE_FRICTION_PREFIX}{PLAN_REVIEWER_ROLE} "
        f"finding={assessment.finding_index} check={_shown(assessment.check)} "
        f"rule={_shown(assessment.rule_id)} reason={assessment.reason} "
        f"{assessment.severity}->{assessment.effective_severity}"
    )


def station_friction(
    spec_records: Iterable[SpecRecord],
    assessments: Iterable[PlanFindingAssessment],
    waived_documents: Iterable[str] = (),
) -> list[str]:
    """The stations' friction tokens: spec, downgrade, then waiver tokens."""
    tokens = list(dict.fromkeys(_spec_token(record) for record in spec_records))
    tokens.extend(_downgrade_token(a) for a in assessments if a.downgraded)
    tokens.extend(
        f"{PLAN_SOUNDNESS_WAIVER_FRICTION_PREFIX}{name}"
        for name in dict.fromkeys(waived_documents)
    )
    return tokens


def _sidecar(doc: ReviewerFindingsDocument, plan_text: str, spec: SpecRecord) -> str:
    findings = [
        {
            "finding_index": a.finding_index,
            "severity": a.severity,
            "effective_severity": a.effective_severity,
            "reason": a.reason,
            "check": a.check,
            "category": a.category,
            "rule_id": a.rule_id,
            "kind": a.kind,
        }
        for a in assess_document(doc, plan_text)
    ]
    return json.dumps(
        {
            "schema_version": SIDECAR_SCHEMA_VERSION,
            "rule_list_version": PLAN_RULE_LIST_VERSION,
            "role": spec.role,
            "spec_source": spec.source,
            "spec_sha256": spec.sha256,
            "plan_sha256": _sha256(plan_text),
            "findings": findings,
        },
        indent=2,
    )


def persist_plan_reviewer_document(
    *,
    session_id: str,
    role: str,
    doc: ReviewerFindingsDocument,
    backend: ExecutorName,
    plan_text: str,
    spec: SpecRecord,
) -> None:
    """Persist the role document, then its classification sidecar (never raises)."""
    _persist_codex_role_document(
        session_id=session_id, role=role, doc=doc, backend=backend
    )
    bundle = diagnostics_bundle_dir(session_id)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    path = bundle / f"{role_slug(role)}-classification-{timestamp}.json"
    try:
        bundle.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, _sidecar(doc, plan_text, spec))
    except OSError:
        _log.warning(
            "codex plan classification sidecar persist failed (session %r)",
            session_id,
        )


__all__ = [
    "PLAN_RULE_DOWNGRADE_FRICTION_PREFIX",
    "PLAN_SOUNDNESS_WAIVER_FRICTION_PREFIX",
    "PLAN_SPEC_FRICTION_PREFIX",
    "SpecRecord",
    "persist_plan_reviewer_document",
    "spec_record",
    "station_friction",
]
