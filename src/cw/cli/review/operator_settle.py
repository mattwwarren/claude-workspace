"""``cw review converge operator-settle`` -- false-positive ingress (#2787).

A clean-mode review that stopped on oscillation (a fixed finding came back) or on
an ``operator_action`` checklist is released without a commit only once every
recurring finding is settled. ``operator-settle`` is how the operator, on the
machine that dispatches, records "this recurring finding is a false positive" in
the ledger's settled memory. It reuses ``cw review settle``'s audit contract
(refuse inside a worker, a gh identity, a reason, an audit event per settle)
but keys on the ledger's finding identity, which is defined for a finding
with no diff anchor (``file: "N/A"``) where ``cw review settle``'s ledger
builder is not.

Steps, in the order that matters:

1. Refuse inside a headless worker, refuse a blank ``--reason``, resolve the gh
   identity and stamp the time.
2. Resolve the dev-queue row; refuse while a worker owns it (``RUNNING``); load
   the ledger and refuse one that belongs to another ticket.
3. Match every entry against the identities the ledger has recorded. Any
   unmatched entry (a mis-copied anchor, #2319) prints the full JSON, exits 1
   and writes nothing, even when other entries matched.
4. Save the ledger, THEN emit one ``review.finding_settled`` event per settled
   identity. The ledger is the authoritative write; an emit failure exits 1
   with the settle already saved, and re-running the same payload refreshes the
   same one-entry-per-identity ledger entries (no duplicate settle) and records
   the missing events.
5. For ``--outcome reject``, record each settled finding on the dev-queue row
   too (#4654), so both review lanes and every later round see it: the row is
   the only record that settles a finding. ``--outcome defer`` writes nothing
   there. A failed row write prints the JSON and exits 1; re-running the same
   payload finishes it.
6. Look the row up again. If a worker started in between, one of two ledger
   writes may have been lost, so print a warning and exit 1; re-running is
   idempotent.
7. Print ``{ledger, settled, unmatched, releasable, row_dispositions, next}``
   and exit 0.
"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import click
from pydantic import BaseModel, ConfigDict, Field

from cw.cli._base import handle_errors
from cw.cli._worker_guard import refuse_inside_dispatch_worker
from cw.cli.review._group import _parse_payload_or_exit
from cw.cli.review.commands import _resolve_settle_actor, _utc_now_iso
from cw.cli.review.converge import (
    converge,
    emit_json,
    require_ledger,
)
from cw.config import load_effective_config
from cw.dev_queue import load_dev_queue
from cw.dev_queue.crud import _find_ticket, resolve_client
from cw.dev_queue.ledger_race import (
    ROW_STARTED_RUNNING_WARNING,
    require_row_not_running,
    row_started_running,
)
from cw.dev_queue.review_records import record_finding_dispositions
from cw.exceptions import CwError
from cw.models.enums import OrchestratorEventType
from cw.review_convergence import (
    LEDGER_RELATIVE_PATH,
    SettleTarget,
    finding_identity,
    ledger_transaction,
    load_round_verdict,
    operator_settle,
    operator_settle_event_payload,
    release_cause,
    save_ledger,
)
from cw.review_finding_dispositions import (
    FindingDisposition,
    build_finding_disposition_ledger,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import TicketTask
    from cw.review_convergence import (
        ConvergenceLedger,
        FindingIdentity,
        OperatorSettleReport,
        SettledEntry,
    )

_SETTLE_IN_WORKER_MSG = (
    "Refusing to settle a review finding from inside a dispatch worker "
    "(.claude/cw-context.json reports headless). A ledger entry silently "
    "suppresses every future re-raise of that finding, so a worker must not "
    "mint one for its own reviewer. Hand the payload to the orchestrator "
    "session, which runs `cw review converge operator-settle` outside the worker."
)
_UNMATCHED_HINT = (
    "no ledger entry was written. Each entry must match an identity the ledger "
    "already recorded (stop_identities, fixed or settled): copy severity, file "
    "and summary verbatim from `cw review converge status` stop.settle_payload, "
    "or from `nearest` below."
)
_RACE_MESSAGE = (
    "a worker started on this ticket while the settle was being written, so one "
    "of the two ledger writes may have been lost. Run `cw review converge "
    "status` once the ticket parks again and re-run the same operator-settle "
    "(idempotent: one entry per identity, the newest settled_at wins)."
)


#: The file of a finding with no diff anchor; the row ledger cannot key one.
_NO_FILE = "N/A"
_ROW_WRITE_FAILED = (
    "the ledger settle was saved, but recording it on the dev-queue row for "
    "{ticket} failed: {reason}. Until the row holds it, a later review round can "
    "raise the finding again. Re-run the same payload (idempotent)."
)


class _OperatorSettleInput(BaseModel):
    """The ``operator-settle`` request: the findings to settle, verbatim."""

    model_config = ConfigDict(extra="forbid")

    entries: list[SettleTarget] = Field(min_length=1)


def _row_ledger_path(row: TicketTask) -> Path:
    """The ledger inside the parked row's worktree, or a ``CwError``."""
    if row.worktree_path is None:
        msg = (
            f"dev-queue row for {row.ticket_id} has no worktree_path, so its "
            "ledger cannot be located; pass --ledger <path>"
        )
        raise CwError(msg)
    return row.worktree_path / LEDGER_RELATIVE_PATH


def _require_parked(row: TicketTask) -> None:
    require_row_not_running(
        row,
        f"{row.ticket_id} is RUNNING: a live worker owns the convergence "
        "ledger. Settle after the ticket parks.",
    )


def _emit_operator_settle_events(
    entries: Sequence[SettledEntry], ticket_id: str
) -> None:
    """One ``review.finding_settled`` audit event per settled identity.

    Runs after the ledger write. Raises rather than degrading, as ``cw review
    settle`` does: the settle is already saved, so a failure names the re-run
    that records the missing events. A re-run matches the same identities,
    refreshes their one ledger entry (newest wins) and emits the events again.
    """
    from cw.events import record_event

    for entry in entries:
        try:
            record_event(
                OrchestratorEventType.REVIEW_FINDING_SETTLED,
                payload=operator_settle_event_payload(entry),
                correlation_id=ticket_id,
            )
        except OSError as exc:
            msg = (
                "Could not record the review.finding_settled audit event for "
                f"{entry.identity.file} ({entry.identity.summary_normalized!r}): "
                f"{exc}. The ledger settle was saved, but a suppression with "
                "no audit record is invisible. Fix the event store and re-run "
                "the same payload: it refreshes the same ledger entries (no "
                "duplicate) and records the missing events."
            )
            raise CwError(msg) from exc


def _load_owned_ledger(path: Path, ticket_id: str) -> ConvergenceLedger:
    """The ledger at *path*, refused when it belongs to another ticket (R21)."""
    ledger = require_ledger(path)
    if ledger.ticket_id != ticket_id:
        msg = (
            f"the ledger at {path} belongs to ticket {ledger.ticket_id}, not "
            f"{ticket_id}; refusing to settle against another ticket's review"
        )
        raise CwError(msg)
    return ledger


def _settle_locked(
    target_path: Path,
    ticket_id: str,
    payload: _OperatorSettleInput,
    *,
    actor: str,
    reason: str,
    now: str,
    outcome: str,
) -> OperatorSettleReport:
    with ExitStack() as stack:
        try:
            locked = stack.enter_context(ledger_transaction(target_path))
        except FileNotFoundError as exc:
            msg = (
                f"no convergence ledger at {target_path};"
                " run 'cw review converge init' first"
            )
            raise CwError(msg) from exc
        except OSError as exc:
            msg = f"cannot lock the convergence ledger at {target_path}: {exc}"
            raise CwError(msg) from exc
        ledger = _load_owned_ledger(locked, ticket_id)
        try:
            updated, report = operator_settle(
                ledger,
                payload.entries,
                actor=actor,
                reason=reason,
                now=now,
                outcome="defer" if outcome == "defer" else "reject",
            )
        except ValueError as exc:
            raise CwError(str(exc)) from exc
        if report.unmatched:
            emit_json(
                {
                    "ledger": str(target_path),
                    "written": False,
                    "settled": [],
                    "unmatched": [u.model_dump(mode="json") for u in report.unmatched],
                    "releasable": release_cause(ledger) is not None,
                    "hint": _UNMATCHED_HINT,
                }
            )
            raise click.exceptions.Exit(1)
        save_ledger(locked, updated)
    return report


def _verbatim_summaries(
    ledger_path: Path, entries: Sequence[SettledEntry], targets: Sequence[SettleTarget]
) -> dict[FindingIdentity, set[str]]:
    """Each settled identity's summaries: the payload's, plus every verbatim one.

    The row key digests the summary byte for byte, but the ledger and the settle
    payload keep the whitespace-normalized text. The persisted round verdicts
    hold what the reviewer wrote. A round whose verdict cannot be read adds
    nothing, and the normalized text still keys the record.
    """
    summaries = {e.identity: {e.identity.summary_normalized} for e in entries}
    for target in targets:
        known = summaries.get(
            finding_identity(target.severity, target.file, target.summary)
        )
        if known is not None:
            known.add(target.summary)
    for recorded in require_ledger(ledger_path).rounds:
        try:
            verdict = load_round_verdict(ledger_path, recorded.round)
        except (OSError, ValueError):
            continue
        for accepted in verdict.accepted:
            finding = accepted.finding
            known = summaries.get(
                finding_identity(
                    finding.severity,
                    finding.file,
                    finding.summary,
                    fingerprint=finding.fingerprint,
                )
            )
            if known is not None:
                known.add(finding.summary)
    return summaries


class _RowDismissals(NamedTuple):
    """The row records an operator reject writes, and what cannot be one."""

    ledger: dict[str, FindingDisposition]
    skipped: list[dict[str, str]]


def _row_dismissals(
    ledger_path: Path, report: OperatorSettleReport, targets: Sequence[SettleTarget]
) -> _RowDismissals:
    """Build the ``REJECTED`` row records for *report*'s rejects (#4654)."""
    rejects = [entry for entry in report.settled if entry.outcome == "reject"]
    skipped: list[dict[str, str]] = []
    keyable: list[SettledEntry] = []
    for entry in rejects:
        reason = _unkeyable_reason(entry)
        if reason is None:
            keyable.append(entry)
            continue
        skipped.append(
            {
                "file": entry.identity.file,
                "summary": entry.identity.summary_normalized,
                "reason": reason,
            }
        )
    if not keyable:
        return _RowDismissals({}, skipped)
    summaries = _verbatim_summaries(ledger_path, keyable, targets)
    records = build_finding_disposition_ledger(
        (
            entry.identity.file,
            summary,
            FindingDisposition(
                outcome="REJECTED",
                rationale=entry.rationale.strip(),
                recorded_at=entry.settled_at or "",
                actor=entry.actor or "",
                reviewed_sha=entry.reviewed_sha or "",
                summary=summary,
            ),
        )
        for entry in keyable
        for summary in sorted(summaries[entry.identity])
    )
    return _RowDismissals(records, skipped)


def _unkeyable_reason(entry: SettledEntry) -> str | None:
    """Why *entry* cannot be a row record, or ``None`` when it can."""
    if entry.identity.file == _NO_FILE:
        return "no file to key on"
    if not (entry.reviewed_sha or "").strip():
        return "no reviewed sha"
    return None


def _record_row_dismissals(
    dismissals: _RowDismissals, ticket_id: str, client: str
) -> dict[str, object]:
    """Write *dismissals* onto the row; the ``row_dispositions`` output.

    Bounded lock: this is an operator entry point. It runs outside
    ``ledger_transaction``, which must not enter the queue.
    """
    not_applied: tuple[str, ...] = ()
    if dismissals.ledger:
        not_applied = record_finding_dispositions(
            ticket_id, client, dismissals.ledger, bounded=True
        ).not_applied
    return {
        "recorded": sorted(set(dismissals.ledger) - set(not_applied)),
        "not_applied": list(not_applied),
        "skipped": dismissals.skipped,
    }


@converge.command(name="operator-settle")
@click.argument("path")
@click.option("--ticket-id", required=True, help="The parked ticket to settle for.")
@click.option("--client", "-c", default=None, help="Client the ticket belongs to.")
@click.option(
    "--reason",
    required=True,
    type=str,
    help="Why these findings are false positives. Required; recorded on every entry.",
)
@click.option(
    "--ledger",
    "ledger_override",
    default=None,
    type=click.Path(path_type=Path, dir_okay=False),
    help=(
        "The ledger to settle. Default: .cw/review-convergence.json inside the "
        "dev-queue row's worktree."
    ),
)
@click.option(
    "--outcome",
    type=click.Choice(["reject", "defer"]),
    default="reject",
    show_default=True,
    help=(
        "reject (the default) silences a false positive. defer (#3039) accepts a"
        " repo review engine MUST_FIX finding for the rest of the run; every"
        " entry must carry its engine fingerprint."
    ),
)
@handle_errors
def converge_operator_settle(
    path: str,
    ticket_id: str,
    client: str | None,
    reason: str,
    ledger_override: Path | None,
    outcome: str,
) -> None:
    """Settle recurring review findings you judge false positives (#2787).

    PATH is a file or '-'. Payload: {"entries": [{"severity": "MUST_FIX" |
    "SHOULD_FIX", "file": "<path or N/A>", "summary": "<finding summary>"}]}.
    `converge status` (`stop.settle_payload`) and the convergence history
    comment print it ready to paste.

    Run it on the machine that dispatches, once the ticket has parked, then
    `cw dev-queue requeue <T> -c <C>`: an oscillation stop releases on the
    same tip once every recurring finding is settled, and an operator_action
    stop releases on the same tip regardless. Only an identity the ledger
    already recorded can be settled; an entry that matches nothing prints the
    full JSON with its nearest recorded identity, exits 1 and writes nothing
    (all or nothing). There is no flag that bypasses the match.

    The ledger is the row's worktree ledger unless --ledger names one; either
    way its ticket must be --ticket-id. Writes the ledger, then emits one
    `review.finding_settled` event per settled identity; if the emit fails,
    re-run the same payload (one ledger entry per identity, so nothing
    duplicates) to record the events. A reject is then recorded on the
    dev-queue row, like `cw review settle`, so a later review round does not
    re-raise it; a finding with no file to key on ("N/A") stays ledger-only and
    is listed in `row_dispositions.skipped`. If that write fails the command
    prints the JSON and exits 1: re-run the same payload. Refused inside a
    headless worker, with a blank --reason, with no gh identity, and while the
    row is RUNNING.
    """
    refuse_inside_dispatch_worker(_SETTLE_IN_WORKER_MSG)
    if not reason.strip():
        msg = (
            "--reason must not be blank: a suppression with no stated reason "
            "is not an audit record"
        )
        raise CwError(msg)
    actor = _resolve_settle_actor()
    now = _utc_now_iso()
    payload = _parse_payload_or_exit(path, _OperatorSettleInput)

    resolved_client = resolve_client(ticket_id, load_effective_config(), client)
    row = _find_ticket(load_dev_queue(), ticket_id, resolved_client)
    _require_parked(row)
    target_path = ledger_override or _row_ledger_path(row)
    report = _settle_locked(
        target_path,
        ticket_id,
        payload,
        actor=actor,
        reason=reason,
        now=now,
        outcome=outcome,
    )
    _emit_operator_settle_events(report.settled, ticket_id)
    result: dict[str, object] = {
        "ledger": str(target_path),
        "settled": [e.model_dump(mode="json") for e in report.settled],
        "unmatched": [],
        "releasable": report.releasable,
        "next": f"cw dev-queue requeue {ticket_id} -c {resolved_client}",
    }
    try:
        result["row_dispositions"] = _record_row_dismissals(
            _row_dismissals(target_path, report, payload.entries),
            ticket_id,
            resolved_client,
        )
    except (CwError, OSError) as exc:
        emit_json(result)
        raise CwError(_ROW_WRITE_FAILED.format(ticket=ticket_id, reason=exc)) from exc
    if row_started_running(ticket_id, resolved_client):
        result["warning"] = ROW_STARTED_RUNNING_WARNING
        emit_json(result)
        raise CwError(_RACE_MESSAGE)
    emit_json(result)
