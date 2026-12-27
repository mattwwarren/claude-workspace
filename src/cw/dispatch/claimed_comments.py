"""Look up the comment ids sessions reported posting (RFC 0028 H2, #4598).

A session reports what its tracker tool returned. On GitHub that can be a URL
or a number, which no reader can compare to a comment, so ``cw.posted_comments``
holds every comment grant of the ticket until the id is settled here:

- a match rewrites the claim to the comment's node id;
- a successful lookup without a match releases the hold and warns;
- a failed lookup keeps the hold and is retried on a later tick.

Every other tracker reports the id its own tools use, so a claim is compared to
the row's stored snapshot, never refreshed, and nothing is held.

Two entry points, both best-effort and never raising:
:func:`resolve_ticket_claims` right after a Stop hook stored a result, and
:func:`sweep_claimed_comments` once per dispatch tick, after completions are
consumed and before any claim or spawn. ``gh`` runs with no lock held; the
outcome is then applied under ``dev_queue_lock`` to a freshly loaded store.

The sweep starts a ``gh`` lookup only inside
:data:`CLAIM_SWEEP_BUDGET_SECONDS`, never-attempted tickets first and then the
oldest attempt, so a failing ticket goes to the back of the line. Deferring is
safe: an unresolved claim holds.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from cw.bindings_block import effective_tickets_system
from cw.config import load_effective_clients
from cw.dev_queue import dev_queue_lock, load_dev_queue, save_dev_queue
from cw.exceptions import CwError
from cw.gh import fetch_issue_comments
from cw.posted_comments import merge_claim, report_unmarked, ticket_rows
from cw.ticket_snapshot import read
from cw.tracker import TRACKER_GITHUB_ISSUES, resolve_tracker
from cw.worktree import _git_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from cw.models import ClientConfig, DevQueueStore, TicketTask
    from cw.ticket_snapshot import SnapshotComment

_log = logging.getLogger("cw.dispatch")

#: Timeout of the one ``gh`` call per ticket.
CLAIM_LOOKUP_TIMEOUT_SECONDS: Final = 10
#: Checked before each ``gh`` call, so a tick spends at most this plus one call.
CLAIM_SWEEP_BUDGET_SECONDS: Final = 10.0

#: Sorts a never-attempted ticket ahead of every attempted one.
_NEVER: Final = datetime.min.replace(tzinfo=UTC)

#: The numeric REST id in a bare number, a comment URL or a REST API URL.
_NUMERIC_ID = re.compile(r"(?:\A|#issuecomment-|/issues/comments/)([0-9]+)\Z")


@dataclass(frozen=True)
class _Group:
    """The claims of one ticket that no lookup has settled."""

    client: str
    ticket_id: str
    claims: frozenset[str]
    last_attempt_at: datetime


@dataclass(frozen=True)
class _Lookup:
    """What one lookup found.

    ``matched`` maps a reported value to the comment's id. ``failed`` means the
    tracker could not be read, so nothing about the claims is known.
    """

    matched: Mapping[str, str] = field(default_factory=dict)
    comments: Sequence[SnapshotComment | Mapping[str, object]] = ()
    failed: bool = False
    #: A miss releases the hold (GitHub only; other trackers have none).
    releases: bool = False


def _pending_groups(store: DevQueueStore) -> list[_Group]:
    """Unsettled claims per ticket, over rows of any status, in retry order."""
    claims: dict[tuple[str, str], set[str]] = {}
    attempts: dict[tuple[str, str], list[datetime]] = {}
    for row in store.tasks:
        for claim in row.posted_comments:
            if claim.looked_up:
                continue
            key = (row.client, row.ticket_id)
            claims.setdefault(key, set()).add(claim.comment_id)
            attempts.setdefault(key, []).append(claim.last_attempt_at or _NEVER)
    groups = [
        _Group(client, ticket_id, frozenset(ids), min(attempts[client, ticket_id]))
        for (client, ticket_id), ids in claims.items()
    ]
    return sorted(groups, key=lambda group: group.last_attempt_at)


def _reads_gh(client: ClientConfig) -> bool:
    """Whether *client*'s tickets are read through ``gh``; an unset tracker is.

    The binding-first system, like the codex PLAN stage's ``mcp_target``.
    """
    system = effective_tickets_system(
        client.bindings.tickets, resolve_tracker(client.workspace_path) or None
    )
    return system in (None, TRACKER_GITHUB_ISSUES)


def _matching_id(value: str, comments: Sequence[Mapping[str, object]]) -> str | None:
    """The id of the comment *value* names, or None when there is none."""
    numeric = _NUMERIC_ID.search(value)
    suffix = f"#issuecomment-{numeric.group(1)}" if numeric is not None else None
    for comment in comments:
        comment_id = comment.get("id")
        url = str(comment.get("url") or "")
        if not isinstance(comment_id, str) or not comment_id:
            continue
        if value in (comment_id, url) or (suffix is not None and url.endswith(suffix)):
            return comment_id
    return None


def _lookup_github(group: _Group, client: ClientConfig) -> _Lookup:
    comments = fetch_issue_comments(
        group.ticket_id, CLAIM_LOOKUP_TIMEOUT_SECONDS, cwd=_git_dir(client)
    )
    if comments is None:
        _log.warning(
            "claimed comment lookup failed ticket_id=%s client=%s",
            group.ticket_id,
            group.client,
        )
        return _Lookup(failed=True)
    matched: dict[str, str] = {}
    for value in sorted(group.claims):
        comment_id = _matching_id(value, comments)
        if comment_id is None:
            _log.warning(
                "claimed comment id not found on ticket; hold released"
                " ticket_id=%s comment_id=%s",
                group.ticket_id,
                value,
            )
        else:
            matched[value] = comment_id
    return _Lookup(matched=matched, comments=comments, releases=True)


def _stored_comments(rows: Sequence[TicketTask]) -> Sequence[SnapshotComment]:
    """The comments of the ticket's newest readable snapshot, never refreshed."""
    for row in sorted(rows, key=lambda r: r.created_at, reverse=True):
        try:
            snapshot = read(row)
        except (CwError, OSError) as exc:
            _log.warning(
                "claimed comment lookup: stored snapshot unreadable ticket_id=%s"
                " client=%s error=%s",
                row.ticket_id,
                row.client,
                type(exc).__name__,
            )
            continue
        if snapshot is not None:
            return snapshot.comments
    return ()


def _lookup_stored(group: _Group, store: DevQueueStore) -> _Lookup:
    comments = _stored_comments(ticket_rows(store.tasks, group.client, group.ticket_id))
    known = {comment.id for comment in comments}
    for value in sorted(group.claims - known):
        if "://" in value:
            _log.warning(
                "claimed comment id is a URL this tracker cannot convert; it denies"
                " nothing ticket_id=%s comment_id=%s",
                group.ticket_id,
                value,
            )
    matched = {value: value for value in group.claims & known}
    return _Lookup(matched=matched, comments=comments)


def _settle_row(row: TicketTask, group: _Group, lookup: _Lookup) -> bool:
    """Write *lookup* onto *row*'s claims; True if it held any of the group's."""
    now = datetime.now(UTC)
    claims, row.posted_comments = row.posted_comments, []
    touched = False
    for claim in claims:
        if claim.comment_id in group.claims and not claim.looked_up:
            touched = True
            claim.last_attempt_at = now
            if not lookup.failed:
                claim.looked_up = True
                claim.no_match = (
                    lookup.releases and claim.comment_id not in lookup.matched
                )
                claim.comment_id = lookup.matched.get(
                    claim.comment_id, claim.comment_id
                )
        # Two reported forms of one comment become one entry here.
        merge_claim(row, claim)
    return touched


def _apply(group: _Group, lookup: _Lookup) -> None:
    """Store *lookup* on every row of the ticket, in a freshly loaded queue."""
    with dev_queue_lock():
        store = load_dev_queue()
        rows = ticket_rows(store.tasks, group.client, group.ticket_id)
        touched = [_settle_row(row, group, lookup) for row in rows]
        reported = report_unmarked(rows, lookup.comments)
        if any(touched) or reported:
            save_dev_queue(store)


def _settle_group(
    group: _Group, client: ClientConfig, store: DevQueueStore, *, gh: bool
) -> None:
    """Look *group* up and store the outcome; a failure is logged, never raised."""
    try:
        lookup = _lookup_github(group, client) if gh else _lookup_stored(group, store)
        _apply(group, lookup)
    except (OSError, ValueError, CwError) as exc:
        _log.warning(
            "claimed comment lookup not stored ticket_id=%s client=%s error=%s",
            group.ticket_id,
            group.client,
            type(exc).__name__,
        )


def resolve_ticket_claims(client_name: str, ticket_id: str) -> None:
    """Settle one ticket's claims now, right after its result was stored.

    Runs ``gh``: call it with no lock held. Never raises; a claim it could not
    settle stays held for the tick's sweep.
    """
    try:
        store = load_dev_queue()
        group = next(
            (
                g
                for g in _pending_groups(store)
                if (g.client, g.ticket_id) == (client_name, ticket_id)
            ),
            None,
        )
        client = load_effective_clients().get(client_name) if group else None
        gh = client is not None and _reads_gh(client)
    except (OSError, ValueError, CwError) as exc:
        _log.warning(
            "claimed comment lookup skipped ticket_id=%s client=%s error=%s",
            ticket_id,
            client_name,
            type(exc).__name__,
        )
        return
    if group is not None and client is not None:
        _settle_group(group, client, store, gh=gh)


def sweep_claimed_comments(
    clients: Mapping[str, ClientConfig],
    *,
    clock: Callable[[], float] = time.monotonic,
) -> None:
    """Settle every pending claim of *clients*' tickets, within the budget."""
    started = clock()
    deferred = 0
    try:
        store = load_dev_queue()
        for group in _pending_groups(store):
            client = clients.get(group.client)
            if client is None:
                continue
            gh = _reads_gh(client)
            if gh and clock() - started >= CLAIM_SWEEP_BUDGET_SECONDS:
                deferred += 1
                continue
            _settle_group(group, client, store, gh=gh)
    except (OSError, ValueError, CwError) as exc:
        _log.warning(
            "claimed comment sweep stopped error=%s; it resumes next tick",
            type(exc).__name__,
        )
    if deferred:
        _log.info(
            "claimed comment sweep: %d ticket(s) deferred to a later tick"
            " (budget %.0fs); their comment grants stay held",
            deferred,
            CLAIM_SWEEP_BUDGET_SECONDS,
        )
