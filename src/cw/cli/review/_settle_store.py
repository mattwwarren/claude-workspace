"""Recording ``cw review settle`` onto the dev-queue row (#2701, #4654).

``settle`` records its ledger on the ticket's cw dev-queue row, the only record
that settles a finding on either review lane. A row that cannot be recorded
fails the settle on every tracker, with a non-zero exit and no marker: no review
pass reads a marker comment, so posting one alone would settle nothing.

Once the row is recorded, ``settle`` prints the rendered block with the agent
marker after it, for the caller to post as the ticket's disposition comment (RFC
0028 D-2), a human-readable mirror. :func:`settle_stderr_lines` says so on
stderr, so stdout is the comment body and nothing else.

:func:`client_tracker` lives here for review-debt filing (#3041), which picks
its tracker mode from it.

Kept out of :mod:`cw.cli.review.commands`, which already carries all of
``settle``'s payload, provenance and audit logic.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from cw.config import get_client
from cw.dev_queue.review_records import (
    TERMINAL_ROW_STATUSES,
    find_ticket_row,
    record_finding_dispositions,
)
from cw.exceptions import CwError
from cw.tracker import TRACKER_GITHUB_ISSUES, resolve_tracker

if TYPE_CHECKING:
    from cw.review_finding_dispositions import FindingDisposition

_POST_NOTE = (
    "settle: recorded on the dev-queue row. cw posted nothing: the block on "
    "stdout is a human-readable mirror for a comment on {ticket}, and no review "
    "pass reads it back. Post it with your tracker's own tool (`gh issue "
    "comment --body-file` on GitHub)."
)
_NO_ROW_REFUSAL = (
    "Cannot record this settle: {reason}. Only the dev-queue row settles a "
    "finding, so nothing was recorded: no audit event, no marker, no --out "
    "file. Enqueue the ticket and re-run the same payload."
)
_WRITE_FAILED = (
    "The settle audit events were recorded, but the dev-queue row write "
    "failed: {reason}. The finding is not settled. No marker was printed and no "
    "--out file was written. Re-run the same payload once the cause is fixed."
)
_TERMINAL_ROW_NOTE = (
    "Note: ticket '{ticket}' only has a terminal row ({status}). A settle "
    "recorded on it is lost if the ticket is re-enqueued (`cw dev-queue add` "
    "creates a new row and nothing is carried forward): re-run this settle on "
    "the new row."
)
_NOT_APPLIED_NOTE = (
    "Note: {n} settled finding(s) were not applied to the row because it "
    "already holds a newer record for the same key: {keys}. Check "
    "`cw review dispositions {ticket} -c {client}`."
)
#: ``tracker_label`` when the project-config names no tracker system.
_UNSET_TRACKER_LABEL = "unset (no tracking.primary.system in its project-config)"
#: ``tracker_label`` when the client itself cannot be resolved.
_UNRESOLVABLE_TRACKER_LABEL = "unresolvable (the client is not configured)"


class _ClientTracker(NamedTuple):
    """Whether a client is GitHub-tracked, and how a message names its tracker.

    ``system`` is the raw ``tracking.primary.system`` value (None when unset or
    when the client cannot be resolved), so review-debt filing (#3041) can tell
    ``linear`` apart from an unknown tracker with the same strict polarity.
    """

    github: bool
    label: str
    system: str | None = None


def client_tracker(client: str) -> _ClientTracker:
    """Resolve *client*'s tracker with the strict GitHub polarity (R1).

    The same root ``approve.py`` and ``requeue`` resolve it from (the
    client's ``workspace_path``). An unconfigured client is not GitHub: fail
    closed. Public since #3041: ``cw review adjudicate``/``cw review debt``
    read the same polarity to pick the review-debt tracker mode.
    """
    try:
        workspace = get_client(client).workspace_path
    except CwError:
        return _ClientTracker(github=False, label=_UNRESOLVABLE_TRACKER_LABEL)
    system = resolve_tracker(workspace)
    if system is None:
        return _ClientTracker(github=False, label=_UNSET_TRACKER_LABEL)
    return _ClientTracker(
        github=system == TRACKER_GITHUB_ISSUES, label=repr(system), system=system
    )


def _reason(exc: BaseException) -> str:
    """*exc* as a clause: its message without a trailing period, never blank."""
    return str(exc).rstrip(".") or exc.__class__.__name__


def preflight_settle_row(ticket: str, client: str) -> None:
    """Check *ticket*'s row exists before any event is recorded (lock-free).

    Raises:
        CwError: when it does not, so nothing is recorded: no event, no marker,
            no ``--out`` file.
    """
    try:
        find_ticket_row(ticket, client)
    except (CwError, OSError) as exc:
        raise CwError(_NO_ROW_REFUSAL.format(reason=_reason(exc))) from exc


def record_settle_on_row(
    ledger: dict[str, FindingDisposition], ticket: str, client: str
) -> tuple[str, ...]:
    """Merge *ledger* onto *ticket*'s row; the notes about a successful write.

    Bounded lock: ``settle`` is an operator entry point, so a wedged holder
    fails it fast instead of hanging it. A ``LockTimeoutError`` is a
    ``CwError``, so it lands with a vanished row and an unwritable store.

    Raises:
        CwError: when the write fails. The audit events already exist at that
            point; the message says so.
    """
    try:
        recorded = record_finding_dispositions(ticket, client, ledger, bounded=True)
    except (CwError, OSError) as exc:
        raise CwError(_WRITE_FAILED.format(reason=_reason(exc))) from exc
    notes: list[str] = []
    if recorded.row_status in TERMINAL_ROW_STATUSES:
        notes.append(
            _TERMINAL_ROW_NOTE.format(ticket=ticket, status=recorded.row_status.value)
        )
    if recorded.not_applied:
        notes.append(
            _NOT_APPLIED_NOTE.format(
                n=len(recorded.not_applied),
                keys=", ".join(recorded.not_applied),
                ticket=ticket,
                client=client,
            )
        )
    return tuple(notes)


def settle_stderr_lines(notes: tuple[str, ...], ticket: str) -> list[str]:
    """The stderr lines of a recorded settle: its notes, then how to post."""
    return [*notes, _POST_NOTE.format(ticket=ticket)]
