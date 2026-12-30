"""The Plan Reviewer's ledger text, built the same way on both lanes (P8).

Pure text builders over a :class:`~cw.plan_ledger.PlanLedger`: the reviewer's
ledger block, the open-finding lines a park comment lists, the gap, decision
and deadlock lines a block and its comment carry, and the record inputs and
delta-downgrade tokens of one review. ``cw.usage_flow`` reads the
``- Plan Reviewer [MUST_FIX] `` lines and the open-decisions sub-header
written here.
"""

from __future__ import annotations

import textwrap
from typing import TYPE_CHECKING, Final

from cw.dev_queue.plan_station_evidence import PLAN_REVIEWER
from cw.plan_ledger import (
    HELD_DISPUTE_LIMIT,
    STUCK_ROUND_LIMIT,
    FindingKind,
    FindingStatus,
    LedgerFinding,
    PlanLedger,
    ReviewedFinding,
    blocking_gaps,
    changed_sections,
    gating_severity,
    open_decisions,
    reopenable_ids,
)
from cw.plan_review._friction import PLAN_DELTA_DOWNGRADE_FRICTION_PREFIX
from cw.plan_review._plan_rules import PLAN_RULE_LIST_VERSION

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from cw.plan_review._plan_assess import PlanFindingAssessment
    from cw.review_findings import Finding

_MUST_FIX: Final = "MUST_FIX"
_EXEMPT_CITATION: Final = "exempt_citation"
_INDENT: Final = "  "
_NONE_LISTED: Final = "(none)"
_DECISIONS_FILE: Final = "<decisions.md>"
#: The sub-header the open decisions are listed under in block details and
#: the posted comment; ``cw.usage_flow`` mirrors it.
OPEN_DECISIONS_HEADER: Final = "Plan Reviewer open decisions:"
_REASON_OUTSIDE: Final = "outside_changed_sections"
_REASON_REOPENED: Final = "reopened_without_cause"


def resolve_command_text(ticket_id: str, client_name: str) -> str:
    """The command that records an operator resolution on a row."""
    return f"cw dev-queue resolve {ticket_id} -c {client_name} --file {_DECISIONS_FILE}"


def shown_severity(record: LedgerFinding) -> str:
    """The severity a view shows: a delta downgrade always, a rule one per the bar."""
    return (
        record.effective_severity if record.outside_delta else gating_severity(record)
    )


def _visible(records: Sequence[LedgerFinding]) -> list[LedgerFinding]:
    return [record for record in records if not record.record_only]


def open_records(ledger: PlanLedger) -> list[LedgerFinding]:
    """The ledger's open, visible records (findings then carried obligations)."""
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
        f"- {record.id} [{shown_severity(record)} {record.kind.value}] ({heading}):"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})",
        _indented("evidence", record.evidence),
    ]
    lines.extend(_indented("planner dispute", item) for item in record.dispute_evidence)
    return "\n".join(lines)


def _ledger_section(ledger: PlanLedger) -> str:
    opened = [_open_entry(record) for record in open_records(ledger)]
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


def reviewer_context(
    ledger: PlanLedger, plan_text: str, resolutions: str | None
) -> str:
    """The Plan Reviewer's ledger block; ``""`` on a clean first pass.

    *resolutions* is the row's operator resolutions as ``- Round N:`` lines.
    """
    has_records = bool(open_records(ledger) or reopenable_ids(ledger))
    baseline = bool(ledger.reviewed_sections)
    sections: list[str] = []
    if has_records or baseline:
        sections.append(_ledger_section(ledger))
    if baseline:
        sections.append(_changed_section(ledger, plan_text))
    if resolutions is not None:
        sections.append(f"## Operator Resolutions\n\n{resolutions}")
    return "\n\n".join(sections)


def open_finding_lines(
    ledger: PlanLedger, *, exclude: Collection[str] = ()
) -> list[str]:
    """One line per open ledger finding, for a park comment.

    *exclude* names ids the comment already lists (a decision park's items).
    """
    return [
        f"- {record.id} [{shown_severity(record)} {record.kind.value}]"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})"
        for record in open_records(ledger)
        if record.id not in exclude
    ]


def _cause(causes: Sequence[str | None], index: int) -> str | None:
    return causes[index] if index < len(causes) else None


def reviewed_findings(
    findings: Sequence[Finding],
    assessments: Sequence[PlanFindingAssessment],
    causes: Sequence[str | None],
) -> list[ReviewedFinding]:
    """The Plan Reviewer's findings, with P2's classification when it ran.

    ``assessments[i]`` classifies ``findings[i]`` (#4246): both come from the
    one Plan Reviewer document, one to one, as ``causes[i]`` does.
    """
    if not assessments:
        return [
            ReviewedFinding(finding=f, cause=_cause(causes, index))
            for index, f in enumerate(findings)
        ]
    return [
        ReviewedFinding(
            finding=finding,
            kind=FindingKind(assessment.kind),
            effective_severity=assessment.effective_severity,
            rule_id=assessment.rule_id,
            rule_list_version=PLAN_RULE_LIST_VERSION,
            cause=_cause(causes, index),
            mechanical=assessment.reason == _EXEMPT_CITATION,
        )
        for index, (finding, assessment) in enumerate(
            zip(findings, assessments, strict=True)
        )
    ]


def delta_tokens(before: PlanLedger, after: PlanLedger) -> list[str]:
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


def gap_line(record: LedgerFinding) -> str:
    """The ``- Plan Reviewer [<severity>] <id> ...`` line of one blocking gap."""
    return (
        f"- {PLAN_REVIEWER} [{record.original_severity}] {record.id}"
        f" {record.summary} — {record.consequence} (fix: {record.suggested_fix})"
    )


def decision_section(ledger: PlanLedger, resolve_command: str) -> str:
    """The open decisions, under :data:`OPEN_DECISIONS_HEADER`; ``""`` if none."""
    decisions = open_decisions(ledger)
    if not decisions:
        return ""
    lines = [
        f"- {PLAN_REVIEWER} (decision) [{shown_severity(record)}] {record.id}"
        f" {record.summary} — {record.consequence}"
        for record in decisions
    ]
    return (
        f"{OPEN_DECISIONS_HEADER}\n"
        + "\n".join(lines)
        + f"\nRecord each choice with: {resolve_command}"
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


def deadlock_entry(record: LedgerFinding) -> str:
    """One deadlocked gap: its line, both sides and the rule that fired."""
    disputes = record.dispute_evidence or ("none",)
    lines = [
        gap_line(record),
        _indented("Reviewer evidence", record.evidence),
        *(_indented("Planner dispute", item) for item in disputes),
        _indented("Rule", _rules(record)),
    ]
    return "\n".join(lines)


def with_decisions(details: str, decisions: str) -> str:
    """*details* followed by the *decisions* section when there is one."""
    return f"{details}\n{decisions}" if decisions else details


def gap_lines(ledger: PlanLedger) -> tuple[str, ...]:
    """The blocking gap lines, in ledger order."""
    return tuple(gap_line(record) for record in blocking_gaps(ledger))


def gap_details(ledger: PlanLedger, decisions: str) -> str:
    """``blocker.details`` of a gap block: the MUST_FIX lines, then decisions."""
    details = f"{PLAN_REVIEWER} MUST_FIX findings:\n" + "\n".join(gap_lines(ledger))
    return with_decisions(details, decisions)


def deadlock_entries(ledger: PlanLedger) -> tuple[str, ...]:
    """The deadlocked gaps' entries, in ledger order."""
    ids = set(ledger.deadlocked_ids)
    return tuple(
        deadlock_entry(record) for record in blocking_gaps(ledger) if record.id in ids
    )


def deadlock_details(
    ledger: PlanLedger,
    resolve_command: str,
    decisions: str,
    *,
    with_evidence: bool = False,
) -> str:
    """``blocker.details`` of a deadlock: the ids, the release command, the gaps.

    *with_evidence* gives each deadlocked gap its whole
    :func:`deadlock_entry` in place of its line, for a lane that posts those
    entries nowhere else. Either way each open gap has exactly one gap line.
    """
    stuck = set(ledger.deadlocked_ids) if with_evidence else set()
    gaps = (
        deadlock_entry(record) if record.id in stuck else gap_line(record)
        for record in blocking_gaps(ledger)
    )
    details = (
        f"{PLAN_REVIEWER} deadlock on "
        + ", ".join(ledger.deadlocked_ids)
        + f". Release it with: {resolve_command}\n"
        + "\n".join(gaps)
    )
    return with_decisions(details, decisions)


__all__ = [
    "OPEN_DECISIONS_HEADER",
    "deadlock_details",
    "deadlock_entries",
    "deadlock_entry",
    "decision_section",
    "delta_tokens",
    "gap_details",
    "gap_line",
    "gap_lines",
    "open_finding_lines",
    "open_records",
    "resolve_command_text",
    "reviewed_findings",
    "reviewer_context",
    "shown_severity",
    "with_decisions",
]
