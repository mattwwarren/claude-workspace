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
is ``completed``. A new lineage over a completed one carries forward, in
``carried_obligations``, every earlier carried record and every finding not
``resolved`` whose effective severity is ``SHOULD_FIX`` or whose kind is
``decision``.

Logs carry ids, counts and digests only, never finding text.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from typing import TYPE_CHECKING

from cw.dev_queue.crud import _find_ticket
from cw.dev_queue.storage import dev_queue_lock, load_dev_queue, save_dev_queue
from cw.models.branch import resolve_base_branch
from cw.plan_ledger._models import (
    FindingKind,
    FindingStatus,
    LedgerError,
    LedgerFinding,
    LedgerTransitionError,
    LedgerUntrustedError,
    PlanLedger,
    ReviewedFinding,
)
from cw.plan_ledger._sections import section_for
from cw.plan_ledger._store import delete_ledger, read_ledger, write_ledger
from cw.ticket_snapshot._record import current_row

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger("cw.plan_ledger")

_CARRIED_SEVERITY = "SHOULD_FIX"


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
    try:
        return task, read_ledger(task)
    except OSError as exc:
        msg = f"plan ledger unreadable: {type(exc).__name__}"
        raise LedgerUntrustedError(msg, reason="invalid") from exc


def _carries(record: LedgerFinding) -> bool:
    if record.status is FindingStatus.RESOLVED:
        return False
    return (
        record.effective_severity == _CARRIED_SEVERITY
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
        kept = tuple(record for record in stored.findings if _carries(record))
        carried = (*stored.carried_obligations, *kept)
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
) -> LedgerFinding:
    finding = item.finding
    section = section_for(plan_text, file=finding.file, line=finding.line_start)
    return LedgerFinding(
        id=finding_id,
        source_key=key,
        station=station,
        draft_fingerprint=draft_fingerprint,
        raised_round=round_,
        kind=item.kind,
        original_severity=finding.severity,
        effective_severity=item.effective_severity or finding.severity,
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
    )


def _ingest(
    ledger: PlanLedger,
    *,
    station: str,
    plan_text: str,
    draft_fingerprint: str,
    findings: Sequence[ReviewedFinding],
    reviewed: bool,
) -> PlanLedger:
    """*ledger* with this review recorded; the same object when nothing changed."""
    new_round = ledger.draft_fingerprint != draft_fingerprint
    round_ = ledger.round + 1 if new_round else ledger.round
    known = {record.source_key for record in ledger.findings}
    seq = ledger.next_seq
    added: list[LedgerFinding] = []
    for item in findings:
        key = _source_key(station, draft_fingerprint, item)
        if key in known:
            continue
        known.add(key)
        added.append(
            _ledger_finding(
                item,
                finding_id=f"PF-{ledger.lineage_id[:8]}-{seq}",
                key=key,
                station=station,
                plan_text=plan_text,
                draft_fingerprint=draft_fingerprint,
                round_=round_,
            )
        )
        seq += 1
    reviewed_now = reviewed or (not new_round and ledger.reviewed)
    if not new_round and not added and reviewed_now == ledger.reviewed:
        return ledger
    return ledger.model_copy(
        update={
            "round": round_,
            "draft_fingerprint": draft_fingerprint,
            "reviewed": reviewed_now,
            "next_seq": seq,
            "findings": (*ledger.findings, *added),
            "revision": ledger.revision + 1,
        }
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
) -> PlanLedger:
    """Record one station review of one draft; return the ledger as stored.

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
    )
    if updated is stored:
        return updated
    commit_ledger(updated, expected_digest=task.plan_ledger_digest)
    return updated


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
