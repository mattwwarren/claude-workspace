"""The Plan Reviewer's findings-ledger gate (RFC 0024 P3, #4254).

The codex PLAN stations call this module around the Plan Reviewer:

- :func:`reviewer_context` turns the row's ledger into the station block the
  reviewer reads (open and resolved ids, changed sections, the operator's
  resolutions).
- :func:`reviewer_gate` records the reviewer's outcome (binding or advisory)
  and returns the ledger's verdict: invalid statuses, a deadlock, open
  blocking gaps or open decisions. A binding write failure blocks
  ``codex_error``; an advisory one is a friction token only. Before a valid
  binding review is recorded, a ``resolved`` on a decision this dispatch
  did not attribute an answer to is recorded ``open`` instead (#4256).
- :func:`record_revision_disputes` records one revise turn's disputes and the
  ids it was asked to fix.

It never imports ``cw.codex_plan._exits``: the exits and the round loop both
sit above it. Logs carry ids and exception classes only, never finding text.
"""

from __future__ import annotations

import logging
import textwrap
from typing import TYPE_CHECKING, Final

from cw.auto_dev_result.schema._vocab import (
    PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
    PLAN_UNREVIEWABLE_BLOCKER_REASON,
)
from cw.codex_plan._result import draft_body
from cw.codex_plan._stations import PLAN_REVIEWER, StationBlock
from cw.codex_review import CODEX_ERROR
from cw.exceptions import CwError
from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger import (
    HELD_DISPUTE_LIMIT,
    STUCK_ROUND_LIMIT,
    FindingKind,
    FindingStatus,
    LedgerError,
    LedgerFinding,
    LedgerUntrustedError,
    PlanLedger,
    ReviewedFinding,
    blocking_gaps,
    changed_sections,
    coerce_decision_statuses,
    current_ledger,
    ignored_statuses,
    open_decisions,
    record_revision,
    record_station_review,
    reopenable_ids,
    status_errors,
)
from cw.plan_review import (
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX,
    PLAN_DISPUTE_IGNORED_PREFIX,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_STATUS_IGNORED_PREFIX,
)
from cw.plan_review._plan_rules import PLAN_RULE_LIST_VERSION

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from cw.codex_plan._result import FindingDispute
    from cw.codex_plan._run import _Run
    from cw.codex_plan._stations import ReviewerGate, StationsOutcome

_log = logging.getLogger(__name__)

_MUST_FIX: Final = "MUST_FIX"
_EXEMPT_CITATION: Final = "exempt_citation"
_INDENT: Final = "  "
_NONE_LISTED: Final = "(none)"
_PREAMBLE: Final = "(preamble)"
_DECISIONS_FILE: Final = "<decisions.md>"
#: The sub-header the open decisions are listed under in block details and
#: the posted comment; ``cw.usage_flow`` mirrors it.
OPEN_DECISIONS_HEADER: Final = "Plan Reviewer open decisions:"
_REASON_OUTSIDE: Final = "outside_changed_sections"
_REASON_REOPENED: Final = "reopened_without_cause"


def row_resolutions(run: _Run) -> str | None:
    """The row's operator resolutions, oldest first, as ``- Round N:`` lines."""
    ordered = sorted(run.task.operator_resolutions, key=lambda r: r.round)
    return "\n".join(f"- Round {r.round}: {r.text}" for r in ordered) or None


def not_recorded(run: _Run, exc: Exception) -> None:
    """Log and record a ledger write that did not happen, as a friction token."""
    _log.warning(
        "plan ledger not recorded ticket_id=%s client=%s error=%s",
        run.task.ticket_id,
        run.client.name,
        type(exc).__name__,
    )
    run.ledger_friction.append(f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}{type(exc).__name__}")


def resolve_command(run: _Run) -> str:
    """The command that records an operator resolution on this row."""
    return (
        f"cw dev-queue resolve {run.task.ticket_id} -c {run.client.name}"
        f" --file {_DECISIONS_FILE}"
    )


def _shown_severity(record: LedgerFinding) -> str:
    """The gating severity: a delta downgrade shows, P2's rule downgrade does not."""
    return (
        record.effective_severity if record.outside_delta else record.original_severity
    )


def _visible(records: Sequence[LedgerFinding]) -> list[LedgerFinding]:
    return [record for record in records if not record.record_only]


def _open_records(ledger: PlanLedger) -> list[LedgerFinding]:
    return [
        record
        for record in _visible((*ledger.findings, *ledger.carried_obligations))
        if record.status is not FindingStatus.RESOLVED
    ]


def _indented(label: str, text: str) -> str:
    return textwrap.indent(f"{label}: {text}", _INDENT)


def _open_entry(record: LedgerFinding) -> str:
    heading = record.section_heading or "no section"
    lines = [
        f"- {record.id} [{_shown_severity(record)} {record.kind.value}] ({heading}):"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})",
        _indented("evidence", record.evidence),
    ]
    lines.extend(_indented("planner dispute", item) for item in record.dispute_evidence)
    return "\n".join(lines)


def _ledger_section(ledger: PlanLedger) -> str:
    opened = [_open_entry(record) for record in _open_records(ledger)]
    reopenable = set(reopenable_ids(ledger))
    resolved = [
        f"- {record.id} {record.summary}"
        for record in ledger.findings
        if record.id in reopenable
    ]
    return (
        "## Findings Ledger\n\n### Open findings\n\n"
        + ("\n".join(opened) or _NONE_LISTED)
        + "\n\n### Resolved findings\n\n"
        + ("\n".join(resolved) or _NONE_LISTED)
    )


def _changed_section(ledger: PlanLedger, plan_text: str) -> str:
    changed, deleted = changed_sections(ledger, plan_text)
    lines = [f"- {heading}" for heading in changed]
    lines.extend(f"- {heading} (deleted)" for heading in deleted)
    return "## Changed Sections\n\n" + ("\n".join(lines) or _NONE_LISTED)


def reviewer_context(run: _Run, plan_text: str) -> str:
    """The Plan Reviewer's ledger block; ``""`` on a clean first pass.

    An unreadable ledger also gives ``""``: the record step decides what an
    untrusted ledger means.
    """
    try:
        ledger = current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError):
        return ""
    has_records = bool(_open_records(ledger) or reopenable_ids(ledger))
    baseline = bool(ledger.reviewed_sections)
    resolutions = row_resolutions(run)
    sections: list[str] = []
    if has_records or baseline:
        sections.append(_ledger_section(ledger))
    if baseline:
        sections.append(_changed_section(ledger, plan_text))
    if resolutions is not None:
        sections.append(f"## Operator Resolutions\n\n{resolutions}")
    return "\n\n".join(sections)


def open_finding_lines(run: _Run, *, exclude: Collection[str] = ()) -> list[str]:
    """One line per open ledger finding, for a park comment; ``[]`` unreadable.

    *exclude* names ids the comment already lists (a decision park's items).
    """
    try:
        ledger = current_ledger(run.client, run.task.ticket_id)
    except (LedgerError, OSError):
        return []
    return [
        f"- {record.id} [{_shown_severity(record)} {record.kind.value}]"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})"
        for record in _open_records(ledger)
        if record.id not in exclude
    ]


def _cause(stations: StationsOutcome, index: int) -> str | None:
    return stations.causes[index] if index < len(stations.causes) else None


def _reviewed_findings(stations: StationsOutcome) -> list[ReviewedFinding]:
    """The Plan Reviewer's findings, with P2's classification when it ran.

    ``assessments[i]`` classifies ``reviewer_findings[i]`` (#4246): both come
    from the one Plan Reviewer document, one to one, as ``causes[i]`` does.
    """
    if not stations.assessments:
        return [
            ReviewedFinding(finding=f, cause=_cause(stations, index))
            for index, f in enumerate(stations.reviewer_findings)
        ]
    return [
        ReviewedFinding(
            finding=finding,
            kind=FindingKind(assessment.kind),
            effective_severity=assessment.effective_severity,
            rule_id=assessment.rule_id,
            rule_list_version=PLAN_RULE_LIST_VERSION,
            cause=_cause(stations, index),
            mechanical=assessment.reason == _EXEMPT_CITATION,
        )
        for index, (finding, assessment) in enumerate(
            zip(stations.reviewer_findings, stations.assessments, strict=True)
        )
    ]


def _delta_tokens(before: PlanLedger, after: PlanLedger) -> list[str]:
    """A token per MUST_FIX the delta basis newly downgraded in this review."""
    old = {record.id: record for record in before.findings}
    tokens: list[str] = []
    for record in after.findings:
        if not record.outside_delta or record.original_severity != _MUST_FIX:
            continue
        previous = old.get(record.id)
        if previous is None:
            reason = _REASON_OUTSIDE
        elif (
            previous.status is FindingStatus.RESOLVED
            and record.status is FindingStatus.REOPENED
        ):
            reason = _REASON_REOPENED
        else:
            continue
        tokens.append(
            f"{PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX}{PLAN_REVIEWER} {record.id}"
            f" reason={reason} MUST_FIX->SHOULD_FIX"
        )
    return tokens


def _record(
    run: _Run, plan_text: str, stations: StationsOutcome, *, binding: bool
) -> tuple[PlanLedger, PlanLedger, tuple[str, ...]]:
    """Record the review: the ledger before and after, and the status errors."""
    before = current_ledger(run.client, run.task.ticket_id)
    errors = (
        status_errors(before, stations.statuses)
        if binding and stations.plan_reviewed
        else ()
    )
    statuses = stations.statuses
    if binding and stations.plan_reviewed and not errors:
        statuses, coerced = coerce_decision_statuses(
            before, statuses, run.answered_decisions
        )
        run.ledger_friction.extend(
            f"{PLAN_DECISION_UNATTRIBUTED_PREFIX}{PLAN_REVIEWER} {finding_id}"
            " reason=no_attributable_answer"
            for finding_id in coerced
        )
    after = record_station_review(
        run.client,
        run.task.ticket_id,
        station=PLAN_REVIEWER,
        plan_text=plan_text,
        draft_fingerprint=compute_plan_draft_fingerprint(draft_body(plan_text)),
        findings=_reviewed_findings(stations),
        reviewed=stations.plan_reviewed and not errors,
        binding=binding,
        statuses=statuses,
    )
    return before, after, errors


def _gap_line(record: LedgerFinding) -> str:
    return (
        f"- {PLAN_REVIEWER} [{record.original_severity}] {record.id}"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})"
    )


def _decision_section(run: _Run, ledger: PlanLedger) -> str:
    decisions = open_decisions(ledger)
    if not decisions:
        return ""
    lines = [
        f"- {PLAN_REVIEWER} (decision) [{_shown_severity(record)}] {record.id}"
        f" {record.summary} — {record.consequence}"
        for record in decisions
    ]
    return (
        f"{OPEN_DECISIONS_HEADER}\n"
        + "\n".join(lines)
        + f"\nRecord each choice with: {resolve_command(run)}"
    )


def _rules(record: LedgerFinding) -> str:
    rules: list[str] = []
    if record.stuck_rounds >= STUCK_ROUND_LIMIT:
        rules.append(
            f"section unchanged across {record.stuck_rounds} post-revision reviews"
        )
    if record.dispute_count >= HELD_DISPUTE_LIMIT:
        rules.append(f"dispute held {record.dispute_count} times")
    return "; ".join(rules)


def _deadlock_entry(record: LedgerFinding) -> str:
    disputes = record.dispute_evidence or ("none",)
    lines = [
        _gap_line(record),
        _indented("Reviewer evidence", record.evidence),
        *(_indented("Planner dispute", item) for item in disputes),
        _indented("Rule", _rules(record)),
    ]
    return "\n".join(lines)


def _with_decisions(details: str, decision_section: str) -> str:
    return f"{details}\n{decision_section}" if decision_section else details


def _deadlock_block(run: _Run, ledger: PlanLedger, decisions: str) -> StationBlock:
    ids = set(ledger.deadlocked_ids)
    gaps = blocking_gaps(ledger)
    details = (
        f"{PLAN_REVIEWER} deadlock on "
        + ", ".join(ledger.deadlocked_ids)
        + f". Release it with: {resolve_command(run)}\n"
        + "\n".join(_gap_line(record) for record in gaps)
    )
    return StationBlock(
        PLAN_REVIEW_DEADLOCK_BLOCKER_REASON,
        _with_decisions(details, decisions),
        retry_eligible=False,
        role=PLAN_REVIEWER,
        must_fix=tuple(_deadlock_entry(record) for record in gaps if record.id in ids),
        decision_section=decisions,
    )


def ledger_verdict(run: _Run, ledger: PlanLedger) -> StationBlock | None:
    """The ledger's block after a valid binding review, or ``None`` when clear."""
    decisions = _decision_section(run, ledger)
    if ledger.deadlocked_ids:
        return _deadlock_block(run, ledger, decisions)
    gaps = blocking_gaps(ledger)
    if gaps:
        must_fix = tuple(_gap_line(record) for record in gaps)
        details = f"{PLAN_REVIEWER} MUST_FIX findings:\n" + "\n".join(must_fix)
        return StationBlock(
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            _with_decisions(details, decisions),
            retry_eligible=False,
            restates_findings=True,
            role=PLAN_REVIEWER,
            must_fix=must_fix,
            asked_ids=tuple(record.id for record in gaps),
            decision_section=decisions,
        )
    if decisions:
        return StationBlock(
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            decisions,
            retry_eligible=False,
            role=PLAN_REVIEWER,
            decision_section=decisions,
        )
    return None


def _untrusted_block(run: _Run, exc: LedgerUntrustedError) -> StationBlock:
    _log.warning(
        "plan ledger untrusted ticket_id=%s client=%s reason=%s",
        run.task.ticket_id,
        run.client.name,
        exc.reason,
    )
    return StationBlock(
        CODEX_ERROR, f"plan ledger untrusted: {exc.reason}", retry_eligible=False
    )


def _recorded(
    run: _Run, plan_text: str, stations: StationsOutcome, *, binding: bool
) -> tuple[PlanLedger, tuple[str, ...]] | StationBlock | None:
    """Record the review; the ledger and status errors, or the failure's block."""
    try:
        before, after, errors = _record(run, plan_text, stations, binding=binding)
    except LedgerUntrustedError as exc:
        return _untrusted_block(run, exc)
    except (CwError, OSError) as exc:
        not_recorded(run, exc)
        if not binding:
            return None
        details = f"plan ledger not recorded: {type(exc).__name__}"
        return StationBlock(CODEX_ERROR, details, retry_eligible=False)
    run.ledger_friction.extend(_delta_tokens(before, after))
    if binding and not errors:
        run.ledger_friction.extend(
            f"{PLAN_STATUS_IGNORED_PREFIX}{PLAN_REVIEWER} {finding_id}"
            " reason=already_resolved"
            for finding_id in ignored_statuses(before, stations.statuses)
        )
    return after, errors


def _judge(
    run: _Run, stations: StationsOutcome, plan_text: str, *, binding: bool
) -> StationBlock | None:
    if not stations.reviewer_findings and not stations.plan_reviewed:
        return None
    recorded = _recorded(run, plan_text, stations, binding=binding)
    if recorded is None or isinstance(recorded, StationBlock):
        return recorded
    if not binding:
        return None
    after, errors = recorded
    if errors:
        return StationBlock(
            PLAN_UNREVIEWABLE_BLOCKER_REASON,
            f"{PLAN_REVIEWER} returned invalid statuses: " + "; ".join(errors),
            retry_eligible=False,
            role=PLAN_REVIEWER,
        )
    if not stations.plan_reviewed:
        return None
    return ledger_verdict(run, after)


def reviewer_gate(run: _Run, plan_text: str, *, binding: bool) -> ReviewerGate:
    """The Plan Reviewer's ledger gate for one station run over *plan_text*."""

    def gate(stations: StationsOutcome) -> StationBlock | None:
        return _judge(run, stations, plan_text, binding=binding)

    return gate


def record_revision_disputes(
    run: _Run, asked_ids: Sequence[str], disputes: Sequence[FindingDispute]
) -> PlanLedger:
    """Record one revise turn: the first non-blank dispute per asked id.

    An unlisted, duplicate or blank dispute is a friction token. Raises
    whatever the ledger write raises.
    """
    asked = set(asked_ids)
    kept: dict[str, str] = {}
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
        run.ledger_friction.append(
            f"{PLAN_DISPUTE_IGNORED_PREFIX}{PLAN_REVIEWER} reason={reason}"
        )
    return record_revision(
        run.client, run.task.ticket_id, asked_ids=asked_ids, disputes=kept
    )


__all__ = [
    "OPEN_DECISIONS_HEADER",
    "ledger_verdict",
    "not_recorded",
    "open_finding_lines",
    "record_revision_disputes",
    "resolve_command",
    "reviewer_context",
    "reviewer_gate",
    "row_resolutions",
]
