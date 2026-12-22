"""Record Plan Reviewer findings: ingest, store write, then the row's digest.

Order (R4): the queue row is read unlocked (``current_row``), the ledger is
read and checked, the new ledger is computed in memory and written to the
content-addressed store with no lock held. Then, under ``dev_queue_lock``
(the one bounded literal call, allowlisted in ``tests/test_config.py``), the
row is reloaded and its digest compared with the one the ledger was read
from; a mismatch refuses (``stale``), otherwise the digest is set and saved.
The superseded file is deleted only after the save, so a crash anywhere
leaves the row on a readable ledger and a re-run ingests idempotently.

Lineages (R6): a new lineage starts when the row has no ledger or its ledger
is ``completed``. A new lineage over a completed one retains prior carried
records in ``carried_obligations`` as history, and carries forward every
finding not ``resolved`` whose effective severity is ``SHOULD_FIX`` or whose
kind is ``decision``. Carried records start the new lineage with their round
markers, stuck and dispute counters and review hash reset, so unresolved
records can be transitioned and disputed again (#4254 R11). A lineage ends
only through :func:`complete_lineage`, after a successful publish.

Review rounds (#4254): a binding review advances the round and applies the
reviewer's statuses; new findings are judged against the delta baseline;
the stuck counters settle and the deadlock is stamped in the same commit.

Logs carry ids, counts and digests only, never finding text.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw.dev_queue.crud import _find_ticket
from cw.dev_queue.storage import dev_queue_lock, load_dev_queue, save_dev_queue
from cw.models.branch import resolve_base_branch
from cw.plan_ledger._events import emit_decision_park, emit_review, emit_revision
from cw.plan_ledger._models import (
    OBLIGATION_SEVERITY,
    DecisionPark,
    FindingKind,
    FindingStatus,
    LedgerError,
    LedgerFinding,
    LedgerTransitionError,
    PlanLedger,
    ReviewedFinding,
)
from cw.plan_ledger._review import (
    FindingStatusReport,
    apply_statuses,
    deadlocked,
    duplicated_reopenings,
    gating_severity,
    in_delta,
    release_deadlock,
    settle_round,
)
from cw.plan_ledger._sections import delta_section_for, section_for
from cw.plan_ledger._store import delete_ledger, read_ledger, write_ledger
from cw.ticket_snapshot._record import current_row

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from cw.models import ClientConfig, TicketTask
    from cw.plan_ledger._models import ParkDirective, SettledLine
    from cw.review_findings import Severity

_log = logging.getLogger("cw.plan_ledger")

_CARRIED_SEVERITY: Final = "SHOULD_FIX"
_MUST_FIX: Final = "MUST_FIX"
_CARRY_RESET: dict[str, object] = {
    "last_transition_round": None,
    "last_dispute_round": None,
    "stuck_rounds": 0,
    "dispute_count": 0,
    "review_section_hash": None,
    "advisory_raised_at": None,
}


def commit_ledger(ledger: PlanLedger, *, expected_digest: str | None) -> str:
    """Store *ledger* and point the row at it, if the row still holds *expected_digest*.

    Raises :class:`LedgerTransitionError` ``stale`` (the row moved on) with
    the row unchanged. The file at *expected_digest* is deleted only after
    the save; a failed delete is a WARNING.
    """
    digest = write_ledger(ledger)
    with dev_queue_lock(bounded=True):
        store = load_dev_queue()
        task = _find_ticket(store, ledger.ticket_id, ledger.client, warn=False)
        if task.plan_ledger_digest != expected_digest:
            msg = "row plan ledger digest changed since the ledger was read"
            raise LedgerTransitionError(msg, reason="stale")
        task.plan_ledger_digest = digest
        save_dev_queue(store)
    _log.warning(
        "plan ledger committed ticket_id=%s client=%s lineage_id=%s digest=%s"
        " previous_digest=%s revision=%d round=%d findings=%d completed=%s",
        ledger.ticket_id,
        ledger.client,
        ledger.lineage_id,
        digest,
        expected_digest,
        ledger.revision,
        ledger.round,
        len(ledger.findings),
        ledger.completed,
    )
    if expected_digest is not None and expected_digest != digest:
        try:
            delete_ledger(ledger.client, ledger.ticket_id, expected_digest)
        except OSError as exc:
            _log.warning(
                "superseded plan ledger not deleted ticket_id=%s client=%s"
                " digest=%s error=%s",
                ledger.ticket_id,
                ledger.client,
                expected_digest,
                type(exc).__name__,
            )
    return digest


def _row_and_ledger(
    client_name: str, ticket_id: str
) -> tuple[TicketTask, PlanLedger | None]:
    """The live row and its stored ledger; an unreadable file is untrusted."""
    task = current_row(ticket_id, client_name)
    if task is None:
        msg = f"no readable queue row for ticket {ticket_id}"
        raise LedgerError(msg)
    return task, read_ledger(task)


def _carries(record: LedgerFinding) -> bool:
    if record.status is FindingStatus.RESOLVED:
        return False
    return (
        record.effective_severity == OBLIGATION_SEVERITY
        or record.kind is FindingKind.DECISION
    )


def _open_lineage(
    stored: PlanLedger | None, task: TicketTask, base_branch: str
) -> PlanLedger:
    """*stored* when its lineage is open; else a new lineage over it."""
    if stored is not None and not stored.completed:
        if stored.base_branch != base_branch:
            _log.warning(
                "plan ledger base branch changed; lineage kept"
                " ticket_id=%s client=%s lineage_id=%s",
                stored.ticket_id,
                stored.client,
                stored.lineage_id,
            )
        return stored
    carried: tuple[LedgerFinding, ...] = ()
    if stored is not None:
        history = tuple(
            record for record in stored.carried_obligations if _carries(record)
        )
        kept = tuple(record for record in stored.findings if _carries(record))
        carried = tuple(
            record.model_copy(update=_CARRY_RESET) for record in (*history, *kept)
        )
    return PlanLedger(
        ticket_id=task.ticket_id,
        client=task.client,
        base_branch=base_branch,
        lineage_id=uuid.uuid4().hex,
        carried_obligations=carried,
    )


def _source_key(station: str, draft_fingerprint: str, item: ReviewedFinding) -> str:
    """The idempotence key of one station finding on one draft (R7)."""
    finding = item.finding
    line = "" if finding.line_start is None else str(finding.line_start)
    parts = [station, draft_fingerprint, finding.file, line, finding.summary]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def _ledger_finding(
    item: ReviewedFinding,
    *,
    finding_id: str,
    key: str,
    station: str,
    plan_text: str,
    draft_fingerprint: str,
    round_: int,
    outside_delta: bool,
) -> LedgerFinding:
    finding = item.finding
    section = section_for(plan_text, file=finding.file, line=finding.line_start)
    effective: Severity = item.effective_severity or finding.severity
    if outside_delta and finding.severity == _MUST_FIX:
        effective = _CARRIED_SEVERITY
    return LedgerFinding(
        id=finding_id,
        source_key=key,
        station=station,
        draft_fingerprint=draft_fingerprint,
        raised_round=round_,
        kind=item.kind,
        original_severity=finding.severity,
        effective_severity=effective,
        rule_id=item.rule_id,
        rule_list_version=item.rule_list_version,
        file=finding.file,
        line_start=finding.line_start,
        line_end=finding.line_end,
        summary=finding.summary,
        consequence=finding.consequence,
        suggested_fix=finding.suggested_fix,
        evidence=finding.evidence,
        section_heading=section.heading,
        section_hash=section.sha256,
        cause=item.cause,
        mechanical=item.mechanical,
        outside_delta=outside_delta,
    )


def _covers(record: LedgerFinding, incoming: LedgerFinding) -> bool:
    """True when the open *record* already says everything *incoming* says."""
    if (record.source_key, record.kind) != (incoming.source_key, incoming.kind):
        return False
    if incoming.original_severity != _MUST_FIX:
        return True
    if record.original_severity != _MUST_FIX:
        return False
    if gating_severity(incoming) == _MUST_FIX and gating_severity(record) != _MUST_FIX:
        return False
    return incoming.outside_delta or not record.outside_delta


def _new_findings(
    ledger: PlanLedger,
    *,
    station: str,
    plan_text: str,
    draft_fingerprint: str,
    findings: Sequence[ReviewedFinding],
    round_: int,
) -> list[LedgerFinding]:
    """The findings not covered by an open record or an earlier item."""
    covering = [
        record
        for record in ledger.findings
        if not record.record_only and record.status is not FindingStatus.RESOLVED
    ]
    seq = ledger.next_seq
    added: list[LedgerFinding] = []
    for item in findings:
        finding = item.finding
        section = delta_section_for(
            plan_text, file=finding.file, line=finding.line_start
        )
        inside = in_delta(
            ledger.reviewed_sections, section, item.cause, mechanical=item.mechanical
        )
        candidate = _ledger_finding(
            item,
            finding_id=f"PF-{ledger.lineage_id[:8]}-{seq}",
            key=_source_key(station, draft_fingerprint, item),
            station=station,
            plan_text=plan_text,
            draft_fingerprint=draft_fingerprint,
            round_=round_,
            outside_delta=not inside,
        )
        if any(_covers(record, candidate) for record in (*covering, *added)):
            continue
        added.append(candidate)
        seq += 1
    return added


def _advisory_raised(added: Sequence[LedgerFinding]) -> list[LedgerFinding]:
    """*added* with each decision dated as raised by an advisory review."""
    update = {"advisory_raised_at": datetime.now(UTC)}
    return [
        record.model_copy(update=update)
        if record.kind is FindingKind.DECISION
        else record
        for record in added
    ]


def _stamp_deadlock(ledger: PlanLedger) -> PlanLedger:
    ids = tuple(record.id for record in deadlocked(ledger))
    return ledger.model_copy(
        update={
            "deadlocked_ids": ids,
            "deadlock_parked_at": datetime.now(UTC) if ids else None,
        }
    )


def _ingest(
    ledger: PlanLedger,
    *,
    station: str,
    plan_text: str,
    draft_fingerprint: str,
    findings: Sequence[ReviewedFinding],
    reviewed: bool,
    binding: bool = False,
    statuses: Sequence[FindingStatusReport] = (),
    resolved_at: Sequence[datetime] = (),
    settled_lines: Sequence[SettledLine] | None = None,
) -> PlanLedger:
    """*ledger* with this review recorded; the same object when nothing changed.

    A binding review always advances the round; an advisory one only on a
    new draft. Statuses apply only on a binding review whose statuses were
    valid (*reviewed*); otherwise only the duplicated reopenings apply.
    *settled_lines* replaces the stored stamps; ``None`` keeps them.
    """
    working = release_deadlock(ledger, resolved_at)
    if settled_lines is not None:
        working = working.model_copy(update={"settled_lines": tuple(settled_lines)})
    new_draft = ledger.draft_fingerprint != draft_fingerprint
    round_ = ledger.round + 1 if binding or new_draft else ledger.round
    working = working.model_copy(update={"round": round_})
    if binding:
        applied = statuses if reviewed else duplicated_reopenings(working, statuses)
        working = apply_statuses(working, applied, plan_text=plan_text)
    added = _new_findings(
        working,
        station=station,
        plan_text=plan_text,
        draft_fingerprint=draft_fingerprint,
        findings=findings,
        round_=round_,
    )
    if not binding:
        added = _advisory_raised(added)
    working = working.model_copy(
        update={
            "next_seq": working.next_seq + len(added),
            "findings": (*working.findings, *added),
        }
    )
    if binding and reviewed:
        working = _stamp_deadlock(settle_round(working, plan_text))
    reviewed_now = reviewed or (not new_draft and ledger.reviewed)
    if (
        not binding
        and not new_draft
        and not added
        and reviewed_now == ledger.reviewed
        and working.deadlocked_ids == ledger.deadlocked_ids
        and working.deadlock_parked_at == ledger.deadlock_parked_at
        and working.settled_lines == ledger.settled_lines
    ):
        return ledger
    return working.model_copy(
        update={
            "draft_fingerprint": draft_fingerprint,
            "reviewed": reviewed_now,
            "revision": working.revision + 1,
        }
    )


def _with_park(
    ledger: PlanLedger,
    *,
    ordinal: int,
    finding_ids: Sequence[str],
    session_id: str | None = None,
) -> PlanLedger:
    """*ledger* carrying a decision park of *finding_ids* at *ordinal*, now."""
    park = DecisionPark(
        ordinal=ordinal,
        parked_at=datetime.now(UTC),
        finding_ids=tuple(finding_ids),
        session_id=session_id,
    )
    return ledger.model_copy(update={"decision_park": park})


def _with_directive(
    ledger: PlanLedger, directive: ParkDirective, *, session_id: str | None
) -> PlanLedger:
    """*ledger* after a dispatch-ending verdict: count reset, park stored."""
    updated = ledger.model_copy(update={"revisions_used": 0})
    if not directive.decision_ids:
        return updated
    stored = ledger.decision_park.ordinal if ledger.decision_park else 0
    return _with_park(
        updated,
        ordinal=stored + 1,
        finding_ids=directive.decision_ids,
        session_id=session_id,
    )


def record_station_review(
    client: ClientConfig,
    ticket_id: str,
    *,
    station: str,
    plan_text: str,
    draft_fingerprint: str,
    findings: Sequence[ReviewedFinding],
    reviewed: bool,
    binding: bool = False,
    statuses: Sequence[FindingStatusReport] = (),
    park_when: Callable[[PlanLedger], ParkDirective | None] | None = None,
    settled_lines: Sequence[SettledLine] | None = None,
) -> PlanLedger:
    """Record one station review of one draft; return the ledger as stored.

    *binding* marks the gating review of a draft (#4254): it advances the
    round, applies *statuses* when *reviewed*, settles the stuck counters
    and stamps any deadlock. An operator resolution newer than a deadlock
    park releases it first. *settled_lines* (the Claude lane, #4395) are
    stored in the same commit; ``None`` (the codex lane) keeps the stored
    stamps.

    Raises :class:`LedgerUntrustedError` when the stored ledger fails a read
    check, :class:`LedgerError` with no readable row, and whatever the store
    write or the commit raises (a refused cap, an OSError, a lock timeout, a
    stale compare-and-set).
    """
    task, stored = _row_and_ledger(client.name, ticket_id)
    ledger = _open_lineage(stored, task, resolve_base_branch(client, task))
    updated = _ingest(
        ledger,
        station=station,
        plan_text=plan_text,
        draft_fingerprint=draft_fingerprint,
        findings=findings,
        reviewed=reviewed,
        binding=binding,
        statuses=statuses,
        resolved_at=[entry.recorded_at for entry in task.operator_resolutions],
        settled_lines=settled_lines,
    )
    if binding and park_when is not None:
        directive = park_when(updated)
        if directive is not None:
            updated = _with_directive(updated, directive, session_id=task.session_id)
    if updated is stored:
        return updated
    commit_ledger(updated, expected_digest=task.plan_ledger_digest)
    emit_review(ledger, updated, binding=binding)
    return updated


def current_ledger(client: ClientConfig, ticket_id: str) -> PlanLedger:
    """The row's ledger as the next record would see it; nothing is committed."""
    task, stored = _row_and_ledger(client.name, ticket_id)
    return _open_lineage(stored, task, resolve_base_branch(client, task))


def record_revision(
    client: ClientConfig,
    ticket_id: str,
    *,
    asked_ids: Sequence[str],
    disputes: Mapping[str, str],
    count_revision: bool = True,
) -> PlanLedger:
    """Record one revise turn: its disputes and the ids it was asked to fix.

    The asked ids become ``pending_revision_ids``, so the next binding
    review counts them as post-revision. ``revisions_used`` grows by one
    unless *count_revision* is false (the codex lane keeps its own counter).
    Raises like :func:`record_station_review`.
    """
    task, stored = _row_and_ledger(client.name, ticket_id)
    ledger = _open_lineage(stored, task, resolve_base_branch(client, task))
    for finding_id, evidence in disputes.items():
        ledger = ledger.dispute(
            finding_id,
            lineage_id=ledger.lineage_id,
            expected_revision=ledger.revision,
            evidence=evidence,
        )
    updated = ledger.model_copy(
        update={
            "pending_revision_ids": tuple(asked_ids),
            "revision": ledger.revision + 1,
            "revisions_used": ledger.revisions_used + int(count_revision),
        }
    )
    commit_ledger(updated, expected_digest=task.plan_ledger_digest)
    emit_revision(updated)
    return updated


def record_decision_park(
    client: ClientConfig,
    ticket_id: str,
    *,
    ordinal: int,
    finding_ids: Sequence[str],
) -> PlanLedger:
    """Record a decision park (#4256): its ordinal, ids and ``parked_at`` (now).

    Replaces any earlier park of the lineage. Only the codex lane calls this,
    and it names no session, so no row resolution binds to the park
    (#4506). It does not stamp settled lines either, so the stored stamps
    are dropped: a later Claude-lane record cannot place a line it first
    sees after this park, and fails closed on it (#4395). Raises like
    :func:`record_station_review`.
    """
    task, stored = _row_and_ledger(client.name, ticket_id)
    ledger = _open_lineage(stored, task, resolve_base_branch(client, task))
    parked = _with_park(ledger, ordinal=ordinal, finding_ids=finding_ids)
    updated = parked.model_copy(
        update={"revision": ledger.revision + 1, "settled_lines": None}
    )
    commit_ledger(updated, expected_digest=task.plan_ledger_digest)
    emit_decision_park(updated)
    return updated


def reset_revisions(client: ClientConfig, ticket_id: str) -> PlanLedger | None:
    """Zero the row's ``revisions_used``; None when the row has no ledger.

    A standalone commit, for a dispatch-ending verdict that records no review.
    """
    task, stored = _row_and_ledger(client.name, ticket_id)
    if stored is None or stored.revisions_used == 0:
        return stored
    reset = stored.model_copy(
        update={"revisions_used": 0, "revision": stored.revision + 1}
    )
    commit_ledger(reset, expected_digest=task.plan_ledger_digest)
    return reset


def complete_lineage(client: ClientConfig, ticket_id: str) -> PlanLedger | None:
    """Mark the row's lineage completed; None when the row has no ledger."""
    task, stored = _row_and_ledger(client.name, ticket_id)
    if stored is None or stored.completed:
        return stored
    done = stored.model_copy(
        update={"completed": True, "revision": stored.revision + 1}
    )
    commit_ledger(done, expected_digest=task.plan_ledger_digest)
    return done
