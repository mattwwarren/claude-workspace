"""The Claude-native plan lane's ledger service (RFC 0024 P8).

The logic behind ``cw dev-queue plan-ledger {context,record,revise,close}``:
the CLI is a thin wrapper, every input and output is a pydantic model. The
service records into the same findings ledger and decides by the same
:func:`~cw.plan_review.next_action` as the codex PLAN lane.

Plan Reviewer ``record`` and ``revise`` emit ``plan.ledger_recorded`` best effort.
An event failure never fails a ledger write. The parent emits stage events.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw.dev_queue.plan_station_evidence import PLAN_REVIEWER, PLAN_SOUNDNESS_REVIEWER
from cw.exceptions import CwError
from cw.plan_fingerprint import (
    compute_plan_draft_fingerprint,
    leading_bookkeeping_end,
    parse_leading_block,
)
from cw.plan_ledger import (
    FindingStatusReport,
    LedgerError,
    ParkDirective,
    PlanLedger,
    ReviewedFinding,
    SettledLine,
    blocking_gaps,
    coerce_decision_statuses,
    complete_lineage,
    current_ledger,
    ignored_statuses,
    open_decisions,
    record_revision,
    record_station_review,
    reset_revisions,
    status_errors,
)
from cw.plan_review import _view as view
from cw.plan_review._decisions import (
    ROW_SETTLEMENT_PREFIX,
    PlanSettlement,
    answered_decision_ids,
    bind_advisory_resolutions,
    bind_park_resolutions,
    decision_item_id,
    decision_items,
    decision_park_heading,
    source_times,
)
from cw.plan_review._friction import (
    ADVISORY_UNUSABLE_PREFIX,
    PLAN_DECISION_UNATTRIBUTED_PREFIX,
    PLAN_LEDGER_NOT_RECORDED_PREFIX,
    PLAN_STATUS_IGNORED_PREFIX,
    downgrade_token,
    unparsed_output_token,
)
from cw.plan_review._inputs import kept_disputes
from cw.plan_review._instructions import PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS
from cw.plan_review._markers import marker_line
from cw.plan_review._next_action import MAX_PLAN_REVISIONS, NextAction, next_action
from cw.plan_review._plan_assess import assess_document
from cw.plan_review._plan_schema import PlanStationDocument, parse_plan_reviewer_output
from cw.plan_review._quotes import (
    QUOTE_CHECK,
    coerce_mechanical_statuses,
    quote_findings,
)
from cw.plan_review._verdict import (
    BlockingSection,
    CloseReceipt,
    DecisionItem,
    Disposition,
    LedgerVerdict,
    ReviseReceipt,
    VerdictReason,
    disposition_of,
    reason_of,
    render_blocking_sections,
    render_deadlock_sections,
)
from cw.ticket_snapshot._record import current_row

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import ClientConfig, TicketTask
    from cw.plan_review._inputs import RevisionDisputes, SoundnessInput
    from cw.plan_review._plan_assess import PlanFindingAssessment
    from cw.plan_review._quotes import QuoteVerdicts
    from cw.review_findings import Finding

_log = logging.getLogger(__name__)

_OK: Final = "ok"
_MUST_FIX: Final = "MUST_FIX"
_VERDICTS_HEADER: Final = "## Mechanical ticket-quote verdicts"
#: The verdicts block when the Step 1f.2a pre-pass was not available.
VERDICTS_UNAVAILABLE: Final = (
    "unavailable (script absent, stale or exit 2): Check 5 is N/A."
)
#: The verdicts block when the pre-pass ran and every quote matched.
VERDICTS_NONE: Final = "none (script ran, exit 0)"
#: The two message sources ``record`` reads a review from.
SOURCE_SUBAGENT_RECORD: Final = "subagent_record"
SOURCE_FILE: Final = "file"
DECISION_PARK_HEADER: Final = "## Decision Park"
#: Keeps the Plan Reviewer from reporting a status for an answer item id.
DECISION_PARK_NOT_FINDING_IDS: Final = (
    "These are answer item ids for the orchestrator's settlement step, not"
    " ledger finding ids: never put one in `statuses`."
)
#: The dispatch-ending actions that reset the revision count with the review.
_ENDING: Final = frozenset({NextAction.DEADLOCK, NextAction.UNCONVERGED})


def _body(plan_text: str) -> str:
    """*plan_text* without its leading bookkeeping block."""
    return plan_text[leading_bookkeeping_end(plan_text) :]


def _row(client: ClientConfig, ticket_id: str) -> TicketTask:
    task = current_row(ticket_id, client.name)
    if task is None:
        msg = f"no readable queue row for ticket {ticket_id}"
        raise LedgerError(msg)
    return task


def _resolutions(task: TicketTask) -> str | None:
    ordered = sorted(task.operator_resolutions, key=lambda r: r.round)
    return "\n".join(f"- Round {r.round}: {r.text}" for r in ordered) or None


def _verdicts_block(quote_verdicts: QuoteVerdicts | None) -> str:
    if quote_verdicts is None:
        text = VERDICTS_UNAVAILABLE
    elif not quote_verdicts.unmatched:
        text = VERDICTS_NONE
    else:
        text = json.dumps(
            [entry.model_dump() for entry in quote_verdicts.unmatched], indent=2
        )
    return f"{_VERDICTS_HEADER}\n\n{text}"


def _decision_park_section(ledger: PlanLedger) -> str:
    """The stored decision park's still-open item ids and questions (#4395).

    Item ``n`` is the 1-based position in the park's ``finding_ids``; a
    resolved item is skipped without renumbering the rest. Empty with no
    park or nothing open.
    """
    park = ledger.decision_park
    if park is None:
        return ""
    open_by_id = {record.id: record for record in open_decisions(ledger)}
    lines: list[str] = []
    for number, finding_id in enumerate(park.finding_ids, start=1):
        record = open_by_id.get(finding_id)
        if record is None:
            continue
        (item,) = decision_items([record])
        lines.append(f"- {decision_item_id(park.ordinal, number)}: {item['question']}")
    if not lines:
        return ""
    heading = decision_park_heading(park.ordinal)
    return "\n".join(
        [DECISION_PARK_HEADER, DECISION_PARK_NOT_FINDING_IDS, heading, *lines]
    )


def context_text(
    client: ClientConfig,
    ticket_id: str,
    plan_text: str,
    quote_verdicts: QuoteVerdicts | None,
) -> str:
    """What the parent appends to the Plan Reviewer's prompt.

    The ledger block (empty on a clean first pass), the mechanical
    ticket-quote verdicts, then the Claude-lane output instructions, which
    carry the closed rule list and the ledger instructions.
    """
    task = _row(client, ticket_id)
    ledger = current_ledger(client, ticket_id)
    sections = [
        view.reviewer_context(ledger, _body(plan_text), _resolutions(task)),
        _decision_park_section(ledger),
        unledgered_context_text(quote_verdicts),
    ]
    return "\n\n".join(section for section in sections if section)


def unledgered_context_text(quote_verdicts: QuoteVerdicts | None) -> str:
    """:func:`context_text` without the ledger's part: verdicts, instructions.

    What the reviewer still needs when the ledger cannot be read (#4397): with
    no output instructions, ``record`` could not parse its answer.
    """
    return (
        f"{_verdicts_block(quote_verdicts)}\n\n"
        f"{PLAN_REVIEWER_CLAUDE_OUTPUT_INSTRUCTIONS}"
    )


def resolve_reviewer_output(
    record_message: str | None, file_message: str | None
) -> tuple[str, str]:
    """The reviewer message and its source: the subagent record wins.

    ``--reviewer-output`` is read only when the record resolves nothing;
    neither is an error naming the fallback.
    """
    if record_message is not None:
        return record_message, SOURCE_SUBAGENT_RECORD
    if file_message is not None:
        return file_message, SOURCE_FILE
    msg = (
        "no Plan Reviewer output: the subagent record resolved nothing and no"
        " --reviewer-output file was given"
    )
    raise CwError(msg)


def _count(client: ClientConfig, ticket_id: str) -> int:
    return current_ledger(client, ticket_id).revisions_used


def _unusable(
    client: ClientConfig,
    ticket_id: str,
    *,
    reason: VerdictReason,
    details: str,
    friction: list[str],
) -> LedgerVerdict:
    """A review that records nothing: ``plan_unreviewable``, count reset."""
    used = _count(client, ticket_id)
    stored = reset_revisions(client, ticket_id)
    return LedgerVerdict(
        action=Disposition.PLAN_UNREVIEWABLE,
        reason=reason,
        friction=friction,
        details=details,
        round=stored.round if stored is not None else 0,
        revisions_used=used,
    )


def _newest_row_source(task: TicketTask) -> str | None:
    """``row:<round>`` of the row's newest resolution; ``None`` with none."""
    if not task.operator_resolutions:
        return None
    newest = max(task.operator_resolutions, key=lambda r: r.recorded_at)
    return f"{ROW_SETTLEMENT_PREFIX}{newest.round}"


def _stamped_lines(
    task: TicketTask, ledger: PlanLedger, plan_text: str
) -> tuple[SettledLine, ...]:
    """The stored stamps plus one per draft line not seen before (#4395).

    Lines match by (entry, occurrence), so a repeated line is a new line. A
    stamp is never dropped or re-dated. A stored park with no stamps on
    record (written before stamps existed, or by the codex lane) cannot
    place the draft's lines before or after it, so they get no source.
    """
    stored = ledger.settled_lines or ()
    unplaceable = ledger.settled_lines is None and ledger.decision_park is not None
    source = None if unplaceable else _newest_row_source(task)
    unseen = Counter(parse_leading_block(plan_text).settled) - Counter(
        line.entry for line in stored
    )
    return (
        *stored,
        *(SettledLine(entry=entry, source=source) for entry in unseen.elements()),
    )


def _claims(lines: Sequence[SettledLine], plan_text: str) -> list[PlanSettlement]:
    """One claim per stamped line with a source that is still in the draft."""
    present = Counter(parse_leading_block(plan_text).settled)
    claims: list[PlanSettlement] = []
    for line in lines:
        if present[line.entry] == 0:
            continue
        present[line.entry] -= 1
        if line.source is None:
            continue
        item_id, _sep, token = line.entry.partition(": ")
        claims.append(PlanSettlement(item_id=item_id, token=token, source=line.source))
    return claims


def _answered(
    task: TicketTask,
    ledger: PlanLedger,
    lines: Sequence[SettledLine],
    plan_text: str,
    park_comment: str | None,
) -> frozenset[str]:
    """The decision ids an operator answer is attributed to.

    The worker's settlement claims, plus the resolutions cw itself ties to
    the stored park or to an advisory-run decision (#4506). A park item one
    resolution answers in two different ways counts through neither.
    """
    resolutions = task.operator_resolutions
    advisory = bind_advisory_resolutions(ledger, open_decisions(ledger), resolutions)
    park = ledger.decision_park
    if park is None:
        return advisory.answered
    times = source_times(resolutions, ())
    claimed = answered_decision_ids(
        park, _claims(lines, plan_text), times, park_comment
    )
    binding = bind_park_resolutions(park, resolutions)
    return advisory.answered | ((claimed | binding.answered) - binding.conflicted)


def _reviewed(
    document: PlanStationDocument,
    assessments: Sequence[PlanFindingAssessment],
    verdicts: QuoteVerdicts | None,
    before: PlanLedger,
) -> list[ReviewedFinding]:
    """The record's findings: the reviewer's (Check 5 dropped) then the quotes."""
    findings: list[Finding] = list(document.findings)
    causes = [
        finding.cause if isinstance(finding.cause, str) else None
        for finding in document.plan_findings
    ]
    kept = list(assessments)
    if verdicts is not None and kept:
        rows = [
            (finding, assessment, cause)
            for finding, assessment, cause in zip(findings, kept, causes, strict=True)
            if assessment.check != QUOTE_CHECK
        ]
        findings = [row[0] for row in rows]
        kept = [row[1] for row in rows]
        causes = [row[2] for row in rows]
    reviewed = view.reviewed_findings(findings, kept, causes)
    if verdicts is not None:
        reviewed.extend(quote_findings(verdicts, before))
    return reviewed


def _statuses(
    document: PlanStationDocument, verdicts: QuoteVerdicts | None, before: PlanLedger
) -> tuple[FindingStatusReport, ...]:
    reports = tuple(
        FindingStatusReport(entry.id, entry.status, entry.cause)
        for entry in document.statuses
    )
    if verdicts is None:
        return reports
    return coerce_mechanical_statuses(verdicts, before, reports)


class _Decision:
    """What the park hook saw: the action and the pre-reset count."""

    def __init__(self, *, invalid: bool) -> None:
        self.invalid = invalid
        self.action: NextAction | None = None
        self.revisions_used = 0

    def __call__(self, ledger: PlanLedger) -> ParkDirective | None:
        self.revisions_used = ledger.revisions_used
        if self.invalid:
            return ParkDirective()
        self.action = next_action(ledger, ledger.revisions_used)
        if self.action is NextAction.DECISION_PARK:
            return ParkDirective(
                decision_ids=tuple(record.id for record in open_decisions(ledger))
            )
        if self.action in _ENDING:
            return ParkDirective()
        return None


def _park_fields(stored: PlanLedger) -> dict[str, object]:
    park = stored.decision_park
    if park is None:
        msg = "a decision park verdict found no stored park"
        raise LedgerError(msg)
    by_id = {record.id: record for record in open_decisions(stored)}
    records = [by_id[finding_id] for finding_id in park.finding_ids]
    return {
        "ids": list(park.finding_ids),
        "decision_items": [
            DecisionItem.model_validate(item) for item in decision_items(records)
        ],
        "decision_item_ids": [
            decision_item_id(park.ordinal, number)
            for number in range(1, len(park.finding_ids) + 1)
        ],
        "park_ordinal": park.ordinal,
        "park_heading": decision_park_heading(park.ordinal),
        "open_findings": view.open_finding_lines(stored, exclude=set(park.finding_ids)),
    }


def _action_fields(
    action: NextAction, stored: PlanLedger, resolve_command: str
) -> dict[str, object]:
    """The verdict fields one binding action carries, from the stored ledger."""
    gap_ids = [record.id for record in blocking_gaps(stored)]
    gaps = BlockingSection(PLAN_REVIEWER, view.gap_lines(stored))
    if action is NextAction.PROCEED:
        return {"marker": marker_line("plan-spec", datetime.now(UTC).date())}
    if action is NextAction.REVISE:
        return {
            "ids": gap_ids,
            "asked_ids": gap_ids,
            "comment": render_blocking_sections([gaps]),
        }
    if action is NextAction.UNCONVERGED:
        details = f"plan review unresolved after {MAX_PLAN_REVISIONS} revisions:\n"
        return {
            "ids": gap_ids,
            "comment": render_blocking_sections([gaps]),
            "details": details + "\n".join(gaps.must_fix),
        }
    if action is NextAction.DEADLOCK:
        decisions = view.decision_section(stored, resolve_command)
        return {
            "ids": list(stored.deadlocked_ids),
            "comment": render_deadlock_sections(
                resolve_command, view.deadlock_entries(stored), decisions
            ),
            "details": view.deadlock_details(stored, resolve_command, decisions),
        }
    return _park_fields(stored)


def _binding_verdict(
    decision: _Decision,
    stored: PlanLedger,
    errors: Sequence[str],
    resolve_command: str,
    friction: list[str],
) -> LedgerVerdict:
    common: dict[str, object] = {
        "friction": friction,
        "round": stored.round,
        "revisions_used": decision.revisions_used,
    }
    if errors:
        return LedgerVerdict.model_validate(
            {
                "action": Disposition.PLAN_UNREVIEWABLE,
                "reason": VerdictReason.INVALID_STATUSES,
                "details": f"{PLAN_REVIEWER} returned invalid statuses: "
                + "; ".join(errors),
                **common,
            }
        )
    action = decision.action or NextAction.PROCEED
    return LedgerVerdict.model_validate(
        {
            "action": disposition_of(action),
            "reason": reason_of(action),
            **common,
            **_action_fields(action, stored, resolve_command),
        }
    )


def _parsed(
    message: str, source: str
) -> tuple[PlanStationDocument | None, list[str], VerdictReason | None, str]:
    """The reviewer document, or why it is unusable (reason and details)."""
    parsed = parse_plan_reviewer_output(message)
    document = parsed[0] if parsed is not None else None
    if parsed is None or not isinstance(document, PlanStationDocument):
        details = (
            f"{PLAN_REVIEWER} output did not parse as a reviewer document"
            f" (source={source}); the final message must be bare JSON"
        )
        return (
            None,
            [unparsed_output_token(source)],
            VerdictReason.REVIEWER_OUTPUT_UNPARSEABLE,
            details,
        )
    rejected = parsed[1]
    if document.reviewer_role != PLAN_REVIEWER or document.status != _OK or rejected:
        details = (
            f"{PLAN_REVIEWER} returned status {document.status} as role"
            f" {document.reviewer_role!r} with {len(rejected)} rejected finding(s):"
            f" {document.detail}"
        )
        return None, [], VerdictReason.REVIEWER_NOT_OK, details
    return document, [], None, ""


def record_review(
    client: ClientConfig,
    ticket_id: str,
    *,
    plan_text: str,
    message: str,
    source: str,
    quote_verdicts: QuoteVerdicts | None = None,
    park_comment: str | None = None,
    advisory: bool = False,
) -> LedgerVerdict:
    """Record one Plan Reviewer review of *plan_text*; return the verdict.

    A binding record that ends the dispatch (decision park, deadlock,
    unconverged, invalid statuses) resets ``revisions_used`` and, for a
    decision park, stores the park, in the review's one ledger commit. An
    unusable reviewer message records nothing and resets the count on its
    own. *advisory* records with ``binding=False`` and never resets or parks;
    its ledger failure, an untrusted ledger included, is a friction token
    (#4397), a binding one raises.
    """
    document, friction, unusable, details = _parsed(message, source)
    if document is None or unusable is not None:
        reason = unusable or VerdictReason.REVIEWER_OUTPUT_UNPARSEABLE
        if advisory:
            # An advisory run never blocks and never resets the count: the
            # unusable output is a friction token, nothing more.
            token = f"{ADVISORY_UNUSABLE_PREFIX}{reason.value}"
            return LedgerVerdict(
                action=Disposition.PROCEED,
                reason=VerdictReason.ADVISORY,
                friction=[*friction, token],
            )
        return _unusable(
            client,
            ticket_id,
            reason=reason,
            details=details,
            friction=friction,
        )
    try:
        return _record(
            client,
            ticket_id,
            plan_text=plan_text,
            document=document,
            quote_verdicts=quote_verdicts,
            park_comment=park_comment,
            advisory=advisory,
        )
    except (CwError, OSError) as exc:
        if not advisory:
            raise
        _log.warning(
            "plan ledger not recorded ticket_id=%s client=%s error=%s",
            ticket_id,
            client.name,
            type(exc).__name__,
        )
        token = f"{PLAN_LEDGER_NOT_RECORDED_PREFIX}{type(exc).__name__}"
        return LedgerVerdict(
            action=Disposition.PROCEED, reason=VerdictReason.ADVISORY, friction=[token]
        )


def _record(
    client: ClientConfig,
    ticket_id: str,
    *,
    plan_text: str,
    document: PlanStationDocument,
    quote_verdicts: QuoteVerdicts | None,
    park_comment: str | None,
    advisory: bool,
) -> LedgerVerdict:
    body = _body(plan_text)
    task = _row(client, ticket_id)
    before = current_ledger(client, ticket_id)
    stamps = _stamped_lines(task, before, plan_text)
    assessments = assess_document(document, body)
    friction = [downgrade_token(a) for a in assessments if a.downgraded]
    statuses = _statuses(document, quote_verdicts, before)
    binding = not advisory
    errors = status_errors(before, statuses) if binding else ()
    if binding and not errors:
        answered = _answered(task, before, stamps, plan_text, park_comment)
        statuses, coerced = coerce_decision_statuses(before, statuses, answered)
        friction.extend(
            f"{PLAN_DECISION_UNATTRIBUTED_PREFIX}{PLAN_REVIEWER} {finding_id}"
            " reason=no_attributable_answer"
            for finding_id in coerced
        )
    decision = _Decision(invalid=bool(errors))
    stored = record_station_review(
        client,
        ticket_id,
        station=PLAN_REVIEWER,
        plan_text=body,
        draft_fingerprint=compute_plan_draft_fingerprint(plan_text),
        findings=_reviewed(document, assessments, quote_verdicts, before),
        reviewed=binding and not errors,
        binding=binding,
        statuses=statuses,
        park_when=decision if binding else None,
        settled_lines=stamps,
    )
    friction.extend(view.delta_tokens(before, stored))
    if advisory:
        return LedgerVerdict(
            action=Disposition.PROCEED,
            reason=VerdictReason.ADVISORY,
            friction=friction,
            open_findings=view.open_finding_lines(stored),
            round=stored.round,
            revisions_used=stored.revisions_used,
        )
    if not errors:
        friction.extend(
            f"{PLAN_STATUS_IGNORED_PREFIX}{PLAN_REVIEWER} {finding_id}"
            " reason=already_resolved"
            for finding_id in ignored_statuses(before, statuses)
        )
    resolve = view.resolve_command_text(ticket_id, client.name)
    return _binding_verdict(decision, stored, errors, resolve, friction)


def _soundness_line(summary: str, consequence: str, suggested_fix: str) -> str:
    return (
        f"- {PLAN_SOUNDNESS_REVIEWER} [{_MUST_FIX}] {summary} — "
        f"{consequence} (fix: {suggested_fix})"
    )


def record_soundness(
    client: ClientConfig, ticket_id: str, soundness: SoundnessInput
) -> LedgerVerdict:
    """The Plan Soundness verdict: ``plan_unsound`` on MUST_FIX, else proceed.

    Nothing is recorded on the ledger; a MUST_FIX ends the dispatch, so the
    revision count is reset (a no-op when the row has no ledger).
    """
    if soundness.verdict != _MUST_FIX:
        return LedgerVerdict(
            action=Disposition.PROCEED,
            reason=VerdictReason.CLEAN,
            marker=marker_line("plan-soundness", datetime.now(UTC).date()),
        )
    lines = tuple(
        _soundness_line(f.summary, f.consequence, f.suggested_fix)
        for f in soundness.findings
    )
    used = _count(client, ticket_id)
    stored = reset_revisions(client, ticket_id)
    return LedgerVerdict(
        action=Disposition.PLAN_UNSOUND,
        reason=VerdictReason.SOUNDNESS_MUST_FIX,
        comment=render_blocking_sections(
            [BlockingSection(PLAN_SOUNDNESS_REVIEWER, lines)]
        ),
        details=f"{PLAN_SOUNDNESS_REVIEWER} MUST_FIX findings:\n" + "\n".join(lines),
        round=stored.round if stored is not None else 0,
        revisions_used=used,
    )


def revise_round(
    client: ClientConfig, ticket_id: str, disputes: RevisionDisputes | None
) -> ReviseReceipt:
    """Record one revision: the asked gap ids, the kept disputes, the count.

    Refuses unless the stored ledger's next action is ``revise``, so a
    revision past the budget, or after a park, is never counted.
    """
    ledger = current_ledger(client, ticket_id)
    action = next_action(ledger, ledger.revisions_used)
    if action is not NextAction.REVISE:
        msg = (
            f"plan-ledger revise refused for {ticket_id}: the ledger's next action"
            f" is {action.value}, not revise"
        )
        raise LedgerError(msg)
    asked = [record.id for record in blocking_gaps(ledger)]
    kept, friction = kept_disputes(asked, disputes.disputes if disputes else [])
    updated = record_revision(client, ticket_id, asked_ids=asked, disputes=kept)
    return ReviseReceipt(
        asked_ids=asked,
        disputed_ids=list(kept),
        friction=friction,
        revisions_used=updated.revisions_used,
    )


def close_round(client: ClientConfig, ticket_id: str) -> CloseReceipt:
    """Complete the lineage after the clean verdict; refuse otherwise."""
    ledger = current_ledger(client, ticket_id)
    action = next_action(ledger, ledger.revisions_used)
    if not ledger.reviewed or action is not NextAction.PROCEED:
        msg = (
            f"plan-ledger close refused for {ticket_id}: the stored review is not"
            f" a clean binding verdict (reviewed={ledger.reviewed},"
            f" next action {action.value})"
        )
        raise LedgerError(msg)
    complete_lineage(client, ticket_id)
    return CloseReceipt(completed=True)


__all__ = [
    "SOURCE_FILE",
    "SOURCE_SUBAGENT_RECORD",
    "VERDICTS_NONE",
    "VERDICTS_UNAVAILABLE",
    "close_round",
    "context_text",
    "record_review",
    "record_soundness",
    "resolve_reviewer_output",
    "revise_round",
    "unledgered_context_text",
]
