"""The ``cw ticket`` command group (RFC 0019 T1, GitHub #3711).

``cw ticket snapshot`` writes a digest-keyed snapshot of a ticket to the store,
stamps the row's digest and renders ``.cw/context.json`` in the current
worktree. On a ``github-issues`` client cw fetches the issue itself; on any
other tracker (including an unset one, strictly by ``resolve_tracker``) it reads
one cw-defined stdin document (``--from-json -``), which is model-reported.

The command also reports, per comment, which purposes it binds for and why
(``trust``, RFC 0028 H1). When cw's state cannot be written, or its queue row
cannot be locked or keeps changing, the run still succeeds: ``recorded`` is
false, the report is complete, and the submission is left in ``.cw/`` for cw to
record later (:mod:`cw.ticket_snapshot._pending`).

Exit codes: 0 ok, 1 refused (a ``CwError``: bad input, no fetchable ticket,
size cap, nothing writable under ``.cw/``), 2 usage.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw._hook_context import _read_cw_context
from cw.auto_dev_result.schema._validators import normalize_posted_comment_ids
from cw.cli._base import handle_errors, main
from cw.config import get_client
from cw.dev_queue import load_dev_queue
from cw.exceptions import CwError, LockTimeoutError
from cw.operator_identity import cached_gh_login
from cw.posted_comments import claim_hold, claimed_ids, is_node_id, ticket_rows
from cw.ticket_snapshot import (
    SnapshotRowMovedError,
    append_pending,
    claimed_pending,
    context_for_client,
    flag_author_conflicts,
    keep_failed,
    list_pending,
    parse_stdin_document,
    previous_snapshot_status,
    record_snapshot,
    record_submission,
    remove_pending,
    render_context,
    snapshot_from_document,
    snapshot_from_github,
    write_context_json,
)
from cw.ticket_snapshot._models import canonical_json, digest_of, enforce_caps
from cw.ticket_snapshot._trust import build_trust_report
from cw.tracker import TRACKER_GITHUB_ISSUES, resolve_tracker

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import ClientConfig
    from cw.ticket_snapshot import PreviousSnapshot, StdinDocument, TicketSnapshot
    from cw.ticket_snapshot._pending import ClaimedSubmission

_log = logging.getLogger("cw.ticket_snapshot")

_ISSUE_NUMBER_RE = re.compile(r"#?\d+")
_CONTEXT_SESSION_KEY = "session_id"
_CONTEXT_CLIENT_KEY = "client"
#: cw's state could not take the record; the run reports trust all the same.
_UNRECORDED_ERRORS = (OSError, LockTimeoutError, SnapshotRowMovedError)


@main.group("ticket", help="Snapshot a ticket into the digest-keyed store.")
def ticket_group() -> None:
    """Ticket snapshot commands (RFC 0019 T1)."""


def _resolve_client(
    client_name: str | None, context: dict[str, object] | None
) -> ClientConfig:
    """``-c``, else ``client`` from cw-context.json; a usage error otherwise."""
    name = client_name
    if name is None and context is not None:
        ctx_client = context.get(_CONTEXT_CLIENT_KEY)
        name = ctx_client if isinstance(ctx_client, str) and ctx_client else None
    if name is None:
        msg = "no client: pass -c/--client or run from a cw worktree"
        raise click.UsageError(msg)
    try:
        return get_client(name)
    except CwError as exc:
        raise click.UsageError(str(exc)) from exc


def _snapshot_for(
    ticket: str, client: ClientConfig, from_json: str | None
) -> tuple[TicketSnapshot, StdinDocument | None]:
    """Fetch from GitHub, or parse the stdin document, by the tracker of the client.

    The document is None on GitHub, where cw fetched the ticket itself.
    """
    if resolve_tracker(client.workspace_path) == TRACKER_GITHUB_ISSUES:
        if from_json is not None:
            msg = (
                "--from-json is refused on a github-issues client: the command"
                " fetches the issue itself"
            )
            raise CwError(msg)
        if not _ISSUE_NUMBER_RE.fullmatch(ticket):
            msg = "TICKET must be an issue number on a github-issues client"
            raise click.UsageError(msg)
        return snapshot_from_github(ticket, client.name, client.workspace_path), None
    if from_json is None:
        msg = "non-GitHub client: pass --from-json - with the ticket document on stdin"
        raise CwError(msg)
    document = parse_stdin_document(click.get_text_stream("stdin").read())
    return snapshot_from_document(document, ticket, client.name), document


@dataclass(frozen=True)
class _Claims:
    """What sessions reported posting on the ticket, over all its rows."""

    ids: frozenset[str] = frozenset()
    hold: bool = False
    readable: bool = True

    def union(self, other: _Claims) -> _Claims:
        """Both sets of claims: a claim read at any point only subtracts."""
        return _Claims(
            self.ids | other.ids,
            self.hold or other.hold,
            self.readable and other.readable,
        )


def _row_claims(snapshot: TicketSnapshot) -> _Claims:
    try:
        tasks = load_dev_queue().tasks
    except (OSError, ValueError, CwError) as exc:
        _log.warning(
            "ticket snapshot claims unreadable ticket_id=%s client=%s error=%s",
            snapshot.ticket_id,
            snapshot.client,
            type(exc).__name__,
        )
        return _Claims(readable=False)
    rows = ticket_rows(tasks, snapshot.client, snapshot.ticket_id)
    ids: frozenset[str] = frozenset().union(*(claimed_ids(row) for row in rows))
    return _Claims(ids, any(claim_hold(row) for row in rows))


def _posted_claims(posted: Sequence[str]) -> _Claims:
    """``--posted-id`` as claims: the caller can only take grants away."""
    ids = normalize_posted_comment_ids(list(posted))
    return _Claims(frozenset(ids), any(not is_node_id(value) for value in ids))


@dataclass(frozen=True)
class _Outcome:
    """The snapshot the run reports on, and what became of its record."""

    snapshot: TicketSnapshot
    digest: str
    previous_digest: str | None
    #: None when the queue could not be read.
    row_found: bool | None
    recorded: bool = False
    row_updated: bool = False
    #: Every earlier snapshot needed for author conflicts could be read.
    compared: bool = True


@dataclass(frozen=True)
class _Submission:
    """One run's fetched ticket and what it needs to be recorded."""

    worktree: Path
    snapshot: TicketSnapshot
    document: StdinDocument | None
    before: PreviousSnapshot
    session_id: str | None
    refresh: bool
    #: GitHub: the fetches left unrecorded that this one supersedes.
    left_before: list[str] = field(default_factory=list)


def _record_claimed(claimed: Sequence[ClaimedSubmission]) -> None:
    """Record what earlier runs left. A refused one is kept and skipped."""
    for submission in claimed:
        try:
            record_submission(submission)
        except _UNRECORDED_ERRORS:
            raise
        except (CwError, ValueError, RecursionError) as exc:
            keep_failed(submission, exc)


def _record(run: _Submission) -> _Outcome:
    """Record earlier submissions, then this one; leave it in ``.cw/`` if refused."""
    snapshot = run.snapshot
    # Only the model-reported stdin path can contradict itself (RFC 0019 R5).
    reported = run.document is not None
    claimed: list[ClaimedSubmission] = []
    try:
        if reported:
            with claimed_pending(
                run.worktree, client=snapshot.client, ticket_id=snapshot.ticket_id
            ) as claimed:
                _record_claimed(claimed)
        record = record_snapshot(
            snapshot,
            refresh=run.refresh,
            detect_author_conflicts=reported,
            compare_previous=reported,
        )
    except _UNRECORDED_ERRORS as exc:
        return _leave(run, claimed, exc)
    remove_pending(run.worktree, run.left_before)
    return _Outcome(
        snapshot=record.snapshot,
        digest=record.snapshot_digest,
        previous_digest=record.previous_digest,
        row_found=record.row_updated,
        recorded=True,
        row_updated=record.row_updated,
        compared=run.before.readable or not reported,
    )


def _flagged_in_memory(
    snapshot: TicketSnapshot, earlier: Sequence[TicketSnapshot | None]
) -> TicketSnapshot:
    """*snapshot* with the conflicts recording *earlier* in order would have set."""
    seen: list[TicketSnapshot] = []
    for candidate in [*earlier, snapshot]:
        if candidate is None:
            continue
        current = candidate
        for previous in seen:
            current, _ = flag_author_conflicts(current, previous)
        if not seen:
            current, _ = flag_author_conflicts(current, None)
        seen.append(current)
    return seen[-1]


def _leave(
    run: _Submission, claimed: Sequence[ClaimedSubmission], error: Exception
) -> _Outcome:
    """Leave the submission for cw to record later, and report from memory."""
    snapshot = run.snapshot
    _log.warning(
        "ticket snapshot not recorded; submission left ticket_id=%s client=%s error=%s",
        snapshot.ticket_id,
        snapshot.client,
        type(error).__name__,
    )
    try:
        append_pending(
            run.worktree,
            client=snapshot.client,
            ticket_id=snapshot.ticket_id,
            session_id=run.session_id,
            document=run.document,
        )
    except OSError as exc:
        msg = f"could not leave the ticket submission under .cw/ ({exc.strerror})"
        raise CwError(msg) from exc
    if run.session_id is None:
        click.echo(
            "warning: no cw session here, so no hook will record this submission;"
            " run the command again to record it",
            err=True,
        )
    # The row may have moved since the run started.
    latest = previous_snapshot_status(snapshot.ticket_id, snapshot.client)
    reported = run.document is not None
    if reported:
        pending = [
            snapshot_from_document(c.document, snapshot.ticket_id, snapshot.client)
            for c in claimed
        ]
        snapshot = _flagged_in_memory(
            snapshot, [run.before.snapshot, latest.snapshot, *pending]
        )
    return _Outcome(
        snapshot=snapshot,
        digest=digest_of(canonical_json(snapshot)),
        previous_digest=latest.digest,
        row_found=latest.row_found,
        compared=(run.before.readable and latest.readable) or not reported,
    )


def _trust(
    outcome: _Outcome, client: ClientConfig, worktree: Path, claims: _Claims
) -> dict[str, object]:
    ctx = context_for_client(client, worktree, resolve_login=False)
    return build_trust_report(
        outcome.snapshot,
        ctx,
        claimed_ids=claims.ids,
        claim_hold=claims.hold,
        readable=claims.readable and outcome.compared,
        gh_login=cached_gh_login() if ctx.github else None,
    )


@ticket_group.command(
    "snapshot",
    help=(
        "Snapshot TICKET into the store and render .cw/context.json here."
        " It reports which comments bind. It does not detect omitted comments,"
        " altered text or a misreported author id."
    ),
)
@click.argument("ticket")
@click.option("-c", "--client", "client_name", default=None, help="Client name.")
@click.option(
    "--from-json",
    "from_json",
    type=click.Choice(["-"]),
    default=None,
    help="Read the ticket document from stdin (non-GitHub clients only).",
)
@click.option("--json", "as_json", is_flag=True, help="Print the result as JSON.")
@click.option("--refresh", is_flag=True, help="Record as a refresh (same behavior).")
@click.option(
    "--posted-id",
    "posted_id",
    multiple=True,
    help=(
        "Id of a comment this session posted; it then grants nothing. Repeatable."
        " On GitHub pass the comment's node id: any other form withholds"
        " approvals and answers from every comment."
    ),
)
@handle_errors
def snapshot_cmd(
    ticket: str,
    client_name: str | None,
    from_json: str | None,
    as_json: bool,
    refresh: bool,
    posted_id: tuple[str, ...],
) -> None:
    """Snapshot TICKET, stamp the row's digest, and render the context file."""
    cwd = Path.cwd()
    context = _read_cw_context(str(cwd))
    client = _resolve_client(client_name, context)
    # Listed before the fetch: a submission left meanwhile keeps its new name.
    left_before = [] if from_json is not None else list_pending(cwd)
    snapshot, document = _snapshot_for(ticket, client, from_json)
    enforce_caps(snapshot)
    raw_session = context.get(_CONTEXT_SESSION_KEY) if context is not None else None
    session = raw_session if isinstance(raw_session, str) and raw_session else None
    claims = _posted_claims(posted_id).union(_row_claims(snapshot))
    outcome = _record(
        _Submission(
            worktree=cwd,
            snapshot=snapshot,
            document=document,
            before=previous_snapshot_status(snapshot.ticket_id, snapshot.client),
            session_id=session,
            refresh=refresh,
            left_before=left_before,
        )
    )
    trust = _trust(outcome, client, cwd, claims.union(_row_claims(snapshot)))
    rendered = render_context(
        outcome.snapshot, outcome.digest, materialized_by_session=session
    )
    try:
        context_path = write_context_json(cwd, rendered)
    except OSError as exc:
        msg = f"could not write .cw/context.json ({exc.strerror})"
        raise CwError(msg) from exc
    comments = len(outcome.snapshot.comments)
    if as_json:
        result = {
            "ticket_id": snapshot.ticket_id,
            "client": snapshot.client,
            "snapshot_digest": outcome.digest,
            "snapshot_fetched_at": rendered["snapshot_fetched_at"],
            "previous_digest": outcome.previous_digest,
            "comments": comments,
            "row_updated": outcome.row_updated,
            "context_path": str(context_path),
            "recorded": outcome.recorded,
            "row_found": outcome.row_found,
            "trust": trust,
        }
        click.echo(json.dumps(result, sort_keys=True))
        return
    click.echo(
        f"snapshot {outcome.digest} ticket={snapshot.ticket_id}"
        f" comments={comments} row_updated={outcome.row_updated}"
        f" recorded={outcome.recorded} -> {context_path}"
    )
