"""The plan review round state machine (RFC 0024 P3, #4254).

Pure: no cw I/O. It reads a :class:`PlanLedger` and returns updated copies;
``cw.plan_ledger._record`` persists them.

- **Statuses.** A binding review names every open id exactly once, ``open``
  or ``resolved``, and may name a resolved id once with ``reopened``.
  :func:`status_errors` reports anything else; the review then applies no
  status (:func:`duplicated_reopenings` is the one exception, so a block
  never drops a reopening).
- **Delta basis.** :func:`in_delta` decides whether a new finding or a
  reopening is judged at its own severity: it is when it is mechanical, on a
  first pass, carries a cause, or sits in a section the last valid binding
  review did not see. Outside the delta a MUST_FIX becomes SHOULD_FIX and is
  flagged ``outside_delta``.
- **Gating.** :func:`blocking_gaps` and :func:`open_decisions` decide whether
  a plan may be approved. A rule-downgraded gap stops blocking when
  :data:`RULE_BAR_ACTIVE` is on. A delta downgrade never blocks.
- **Decision answers.** :func:`coerce_decision_statuses` keeps a reviewer's
  ``resolved`` on a decision only when the operator's answer to it was
  attributed (#4256); otherwise the decision stays open.
- **Deadlock.** A blocking gap whose section is unchanged across two
  post-revision reviews, or whose dispute was held twice, is deadlocked
  until a newer operator resolution releases it.

Records with ``record_only`` (written before schema 2) are in no set here.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from cw.plan_fingerprint import compute_plan_draft_fingerprint
from cw.plan_ledger._models import FindingKind, FindingStatus, LedgerFinding, PlanLedger
from cw.plan_ledger._sections import PLAN_FILE_PATHS, PlanSection, plan_sections

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence
    from datetime import datetime

    from cw.plan_ledger._models import DecisionPark
    from cw.review_findings import Severity

#: Post-revision reviews of an unchanged section that deadlock a gap.
STUCK_ROUND_LIMIT: Final = 2
#: Held disputes that deadlock a gap.
HELD_DISPUTE_LIMIT: Final = 2

STATUS_OPEN: Final = FindingStatus.OPEN.value
STATUS_RESOLVED: Final = FindingStatus.RESOLVED.value
STATUS_REOPENED: Final = FindingStatus.REOPENED.value

_MUST_FIX: Final = "MUST_FIX"
_SHOULD_FIX: Final = "SHOULD_FIX"
_PREAMBLE_LABEL: Final = "(preamble)"
_REOPENED_CHANGED: Final = "reopened: section changed"
_REOPENED_NO_CAUSE: Final = "reopened without a cited cause"


@dataclass(frozen=True)
class FindingStatusReport:
    """One reviewer status for one ledger id: open, resolved or reopened."""

    finding_id: str
    status: str
    cause: str | None = None


def _records(ledger: PlanLedger) -> tuple[LedgerFinding, ...]:
    return tuple(
        record
        for record in (*ledger.findings, *ledger.carried_obligations)
        if not record.record_only
    )


def open_ids(ledger: PlanLedger) -> tuple[str, ...]:
    """Every unresolved record's id, carried records included."""
    return tuple(
        record.id
        for record in _records(ledger)
        if record.status is not FindingStatus.RESOLVED
    )


def reopenable_ids(ledger: PlanLedger) -> tuple[str, ...]:
    """The resolved records of this lineage (carried records cannot reopen)."""
    return tuple(
        record.id
        for record in ledger.findings
        if not record.record_only and record.status is FindingStatus.RESOLVED
    )


def _resolved_ids(ledger: PlanLedger) -> set[str]:
    return {
        record.id
        for record in _records(ledger)
        if record.status is FindingStatus.RESOLVED
    }


def _counts(reports: Sequence[FindingStatusReport]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for report in reports:
        counts[report.finding_id] = counts.get(report.finding_id, 0) + 1
    return counts


def ignored_statuses(
    ledger: PlanLedger, reports: Sequence[FindingStatusReport]
) -> tuple[str, ...]:
    """Resolved ids named exactly once, with ``resolved``: nothing to apply."""
    counts = _counts(reports)
    resolved = _resolved_ids(ledger)
    return tuple(
        report.finding_id
        for report in reports
        if report.finding_id in resolved
        and counts[report.finding_id] == 1
        and report.status == STATUS_RESOLVED
    )


def duplicated_reopenings(
    ledger: PlanLedger, reports: Sequence[FindingStatusReport]
) -> tuple[FindingStatusReport, ...]:
    """The first ``reopened`` report of each reopenable id named more than once."""
    counts = _counts(reports)
    reopenable = set(reopenable_ids(ledger))
    found: dict[str, FindingStatusReport] = {}
    for report in reports:
        if (
            report.finding_id in reopenable
            and counts[report.finding_id] > 1
            and report.status == STATUS_REOPENED
        ):
            found.setdefault(report.finding_id, report)
    return tuple(found.values())


def _single_errors(
    report: FindingStatusReport, opened: set[str], reopenable: set[str]
) -> str | None:
    """The error for an id named exactly once, or None."""
    if report.finding_id in opened:
        if report.status in {STATUS_OPEN, STATUS_RESOLVED}:
            return None
        return f"{report.finding_id}: an open id needs open or resolved"
    if report.status == STATUS_RESOLVED:
        return None
    if report.status == STATUS_REOPENED and report.finding_id in reopenable:
        return None
    return f"{report.finding_id}: a resolved id takes resolved or reopened"


def status_errors(
    ledger: PlanLedger, reports: Sequence[FindingStatusReport]
) -> tuple[str, ...]:
    """Why *reports* are not a valid status set for *ledger*; ``()`` when valid.

    Messages name ledger ids only; ids not on the ledger are counted.
    """
    counts = _counts(reports)
    opened = set(open_ids(ledger))
    known = opened | _resolved_ids(ledger)
    reopenable = set(reopenable_ids(ledger))
    errors = [
        f"{finding_id}: no status" for finding_id in opened if finding_id not in counts
    ]
    errors.extend(
        f"{finding_id}: status given {count} times"
        for finding_id, count in counts.items()
        if finding_id in known and count > 1
    )
    for report in reports:
        if report.finding_id in known and counts[report.finding_id] == 1:
            error = _single_errors(report, opened, reopenable)
            if error is not None:
                errors.append(error)
    unlisted = sum(1 for report in reports if report.finding_id not in known)
    if unlisted:
        errors.append(f"{unlisted} status(es) name ids not on the ledger")
    return tuple(sorted(errors))


def in_delta(
    baseline: Sequence[PlanSection],
    section: PlanSection | None,
    cause: str | None,
    *,
    mechanical: bool,
) -> bool:
    """True when a finding or reopening is judged at its own severity."""
    if mechanical or not baseline:
        return True
    if cause is not None and cause.strip():
        return True
    if section is None:
        return False
    return section.sha256 not in {entry.sha256 for entry in baseline}


def _is_plan_file(file: str) -> bool:
    return PurePosixPath(file).as_posix() in PLAN_FILE_PATHS


def record_section(record: LedgerFinding, plan_text: str) -> PlanSection | None:
    """A ledgered record's section in *plan_text*; ``None`` when it has none."""
    return _record_section_in(record, plan_sections(plan_text))


def _record_section_in(
    record: LedgerFinding, sections: Sequence[PlanSection]
) -> PlanSection | None:
    """Locate a record in a section list already built for this plan."""
    if record.section_heading is not None:
        wanted = record.review_section_hash or record.section_hash
        by_hash = next((s for s in sections if s.sha256 == wanted), None)
        if by_hash is not None:
            return by_hash
        return next((s for s in sections if s.heading == record.section_heading), None)
    if _is_plan_file(record.file) and record.line_start is not None:
        return next((s for s in sections if s.heading is None), None)
    return None


def _with_record(ledger: PlanLedger, record: LedgerFinding) -> PlanLedger:
    """*ledger* with the record of the same id replaced by *record*."""

    def swap(records: Iterable[LedgerFinding]) -> tuple[LedgerFinding, ...]:
        return tuple(record if item.id == record.id else item for item in records)

    return ledger.model_copy(
        update={
            "findings": swap(ledger.findings),
            "carried_obligations": swap(ledger.carried_obligations),
        }
    )


def _record(ledger: PlanLedger, finding_id: str) -> LedgerFinding:
    return next(r for r in _records(ledger) if r.id == finding_id)


def _reopen(
    ledger: PlanLedger, report: FindingStatusReport, plan_text: str
) -> PlanLedger:
    record = _record(ledger, report.finding_id)
    inside = in_delta(
        ledger.reviewed_sections,
        record_section(record, plan_text),
        report.cause,
        mechanical=record.mechanical,
    )
    cause = (report.cause or "").strip()
    evidence = cause or (_REOPENED_CHANGED if inside else _REOPENED_NO_CAUSE)
    moved = ledger.transition(
        record.id,
        lineage_id=ledger.lineage_id,
        from_status=FindingStatus.RESOLVED,
        to_status=FindingStatus.REOPENED,
        expected_revision=ledger.revision,
        evidence=evidence,
    )
    current = _record(moved, record.id)
    if inside:
        severity = (
            current.original_severity
            if current.outside_delta
            else current.effective_severity
        )
        update: dict[str, object] = {
            "outside_delta": False,
            "effective_severity": severity,
        }
    else:
        update = {"outside_delta": True}
        if current.original_severity == _MUST_FIX:
            update["effective_severity"] = _SHOULD_FIX
    return _with_record(moved, current.model_copy(update=update))


def apply_statuses(
    ledger: PlanLedger, reports: Sequence[FindingStatusReport], *, plan_text: str
) -> PlanLedger:
    """*ledger* with every report :func:`ignored_statuses` does not name applied."""
    ignored = set(ignored_statuses(ledger, reports))
    for report in reports:
        if report.finding_id in ignored:
            continue
        if report.status == STATUS_REOPENED:
            ledger = _reopen(ledger, report, plan_text)
            continue
        record = _record(ledger, report.finding_id)
        target = (
            FindingStatus.RESOLVED
            if report.status == STATUS_RESOLVED
            else FindingStatus.OPEN
        )
        ledger = ledger.transition(
            record.id,
            lineage_id=ledger.lineage_id,
            from_status=record.status,
            to_status=target,
            expected_revision=ledger.revision,
        )
    return ledger


def _settled(
    record: LedgerFinding,
    sections: Sequence[PlanSection],
    whole: str,
    pending: set[str],
) -> LedgerFinding:
    section = _record_section_in(record, sections)
    current = section.sha256 if section is not None else whole
    unchanged = record.review_section_hash == current
    if record.id in pending:
        stuck = record.stuck_rounds + 1 if unchanged else 1
        return record.model_copy(
            update={"stuck_rounds": stuck, "review_section_hash": current}
        )
    if record.review_section_hash is not None and not unchanged:
        return record.model_copy(
            update={"stuck_rounds": 0, "review_section_hash": None}
        )
    return record


def settle_round(ledger: PlanLedger, plan_text: str) -> PlanLedger:
    """Advance or reset the stuck counters after a valid binding review.

    Then clear the pending revision ids and take *plan_text*'s sections as
    the new delta baseline.
    """
    whole = compute_plan_draft_fingerprint(plan_text)
    sections = plan_sections(plan_text)
    pending = set(ledger.pending_revision_ids)
    findings = tuple(
        _settled(record, sections, whole, pending)
        if not record.record_only
        and record.kind is FindingKind.GAP
        and record.status is not FindingStatus.RESOLVED
        else record
        for record in ledger.findings
    )
    return ledger.model_copy(
        update={
            "findings": findings,
            "pending_revision_ids": (),
            "reviewed_sections": sections,
        }
    )


def _label(section: PlanSection) -> str:
    return section.heading if section.heading is not None else _PREAMBLE_LABEL


def changed_sections(
    ledger: PlanLedger, plan_text: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(changed, deleted) headings against the baseline; empty with none.

    A section is changed when its hash is not in the baseline, so a moved
    section is not changed. A baseline heading absent from *plan_text* is
    deleted. The preamble is labelled ``(preamble)``.
    """
    baseline = ledger.reviewed_sections
    if not baseline:
        return (), ()
    current = plan_sections(plan_text)
    hashes = {entry.sha256 for entry in baseline}
    headings = {entry.heading for entry in current}
    changed = tuple(_label(s) for s in current if s.sha256 not in hashes)
    deleted = tuple(_label(s) for s in baseline if s.heading not in headings)
    return changed, deleted


#: Whether the rule classifier's effective severity gates planning, on both
#: plan lanes (RFC 0024 P10). Activation requires a ready P9 replay (#4400).
RULE_BAR_ACTIVE: Final[bool] = True


def gating_severity(record: LedgerFinding) -> Severity:
    """*record*'s severity under the rule bar, leaving the delta basis aside."""
    return record.effective_severity if RULE_BAR_ACTIVE else record.original_severity


def blocking_gaps(ledger: PlanLedger) -> tuple[LedgerFinding, ...]:
    """This lineage's open MUST_FIX gaps inside the delta: they block approval."""
    return tuple(
        record
        for record in ledger.findings
        if not record.record_only
        and record.status is not FindingStatus.RESOLVED
        and record.kind is FindingKind.GAP
        and gating_severity(record) == _MUST_FIX
        and not record.outside_delta
    )


def new_must_fix(before: PlanLedger, after: PlanLedger) -> tuple[LedgerFinding, ...]:
    """The findings *after* holds and *before* did not, filed as MUST_FIX.

    The severity is the one the reviewer filed: on an unchanged plan the delta
    rule carries every new gap below the gating bar.
    """
    known = {record.id for record in before.findings}
    return tuple(
        record
        for record in after.findings
        if record.id not in known and record.original_severity == _MUST_FIX
    )


def open_decisions(ledger: PlanLedger) -> tuple[LedgerFinding, ...]:
    """Every unresolved decision, carried ones included, at any severity."""
    return tuple(
        record
        for record in _records(ledger)
        if record.status is not FindingStatus.RESOLVED
        and record.kind is FindingKind.DECISION
    )


@dataclass(frozen=True)
class ParkItems:
    """A decision park's records, in the order its item numbers name them.

    *missing* are the park's ids the ledger holds no record for; *records* then
    lacks them, so it numbers the park only when *missing* is empty. *answered*:
    none of the park's findings is still an open decision.
    """

    records: tuple[LedgerFinding, ...]
    missing: tuple[str, ...]
    answered: bool


def park_items(ledger: PlanLedger, park: DecisionPark) -> ParkItems:
    """*park* looked up in *ledger*, answered items included: they keep numbers."""
    records = {r.id: r for r in (*ledger.findings, *ledger.carried_obligations)}
    still_open = {record.id for record in open_decisions(ledger)}
    return ParkItems(
        records=tuple(records[i] for i in park.finding_ids if i in records),
        missing=tuple(i for i in park.finding_ids if i not in records),
        answered=not still_open.intersection(park.finding_ids),
    )


def coerce_decision_statuses(
    ledger: PlanLedger,
    reports: Sequence[FindingStatusReport],
    answered: Collection[str],
) -> tuple[tuple[FindingStatusReport, ...], tuple[str, ...]]:
    """*reports* with each unanswered ``resolved`` decision turned ``open`` (#4256).

    A ``resolved`` report on an unresolved decision (carried and reopened
    ones included) whose id is not in *answered* becomes ``open`` with no
    cause; the second value is those ids. Every other report, and the order,
    is kept.
    """
    unresolved = {record.id for record in open_decisions(ledger)}
    coerced: list[FindingStatusReport] = []
    ids: list[str] = []
    for report in reports:
        if (
            report.status == STATUS_RESOLVED
            and report.finding_id in unresolved
            and report.finding_id not in answered
        ):
            coerced.append(FindingStatusReport(report.finding_id, STATUS_OPEN))
            ids.append(report.finding_id)
        else:
            coerced.append(report)
    return tuple(coerced), tuple(ids)


def deadlocked(ledger: PlanLedger) -> tuple[LedgerFinding, ...]:
    """The blocking gaps stuck on an unchanged section or a held dispute."""
    return tuple(
        record
        for record in blocking_gaps(ledger)
        if record.stuck_rounds >= STUCK_ROUND_LIMIT
        or record.dispute_count >= HELD_DISPUTE_LIMIT
    )


def approval_pending(ledger: PlanLedger) -> bool:
    """True when an open lineage holds a blocking gap or an open decision."""
    return not ledger.completed and bool(
        blocking_gaps(ledger) or open_decisions(ledger)
    )


def release_deadlock(ledger: PlanLedger, resolved_at: Sequence[datetime]) -> PlanLedger:
    """Release a deadlock park when an operator resolution is newer than it.

    Zeroes the dispute and stuck counters of every deadlocked id; the
    dispute evidence is kept.
    """
    parked = ledger.deadlock_parked_at
    if parked is None or not any(at > parked for at in resolved_at):
        return ledger
    ids = set(ledger.deadlocked_ids)
    for record in _records(ledger):
        if record.id in ids:
            ledger = _with_record(
                ledger,
                record.model_copy(
                    update={
                        "dispute_count": 0,
                        "stuck_rounds": 0,
                        "review_section_hash": None,
                    }
                ),
            )
    return ledger.model_copy(update={"deadlocked_ids": (), "deadlock_parked_at": None})
