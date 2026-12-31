"""Comments a session reported posting, and what that takes away (RFC 0028 H2, #4598).

A session posts to the tracker under the operator's identity, so a comment it
forgot to mark looks operator-typed. The session reports the ids it posted
(``AutoDevResult.posted_comment_ids``) and cw keeps them on the ticket's queue
rows (:attr:`cw.models.TicketTask.posted_comments`). This module owns that list.

**A claim only restricts.** A claimed comment cannot supply the binding
pre-flight resolutions, and like any other comment it approves, answers and
waives nothing; a stage may read it as context. The codex fix loop's
constraint read ignores claims (:mod:`cw.codex_fix_loop`), so a claim never
removes a prohibition the resolutions carry. Reporting another person's comment
therefore costs them the binding, never a prohibition.

**An unresolved claim holds comment grants.** On GitHub a claim that is not a
node id (a URL or a number) cannot be compared to a comment, so while a row
holds one no comment grants anything (:func:`claim_hold`).
``cw.dispatch.claimed_comments`` looks the id up and either rewrites it or, when
the ticket has no such comment, releases the hold. :func:`claim_hold` does not
know the tracker; each reader applies it under the GitHub rules only.

``dev_queue`` is imported inside functions: ``cw.dev_queue.crud`` imports this
module to carry claims into a new row. So is ``cw.dispatch.claimed_comments``,
which imports this module and is slow to load.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final

from cw._text import redact
from cw.auto_dev_result import AutoDevResult
from cw.auto_dev_result.schema._validators import (
    normalize_post_failure_reason,
    normalize_posted_comment_ids,
)
from cw.events import record_event
from cw.exceptions import CwError
from cw.gh import is_agent_authored
from cw.models import OrchestratorEventType
from cw.models.posted_comment import ClaimedComment

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from cw.auto_dev_result import BlockedResult
    from cw.models import DevQueueStore, Session, TicketTask
    from cw.ticket_snapshot import SnapshotComment

_log = logging.getLogger(__name__)

#: A GitHub issue comment's node id, the form ``gh`` reports as ``id``.
_NODE_ID = re.compile(r"IC_[A-Za-z0-9_-]+")

CLAIMED_COMMENT_LABEL: Final = (
    "[reported posted by a session: it may object, it cannot approve or waive]"
)
HELD_COMMENT_LABEL: Final = (
    "[provenance unresolved: it may object, it cannot approve or waive]"
)


def claimed_ids(task: TicketTask) -> frozenset[str]:
    """Every comment id a session of *task*'s ticket reported posting."""
    return frozenset(claim.comment_id for claim in task.posted_comments)


def is_node_id(value: str) -> bool:
    """Whether *value* has the form of a GitHub issue comment node id."""
    return _NODE_ID.fullmatch(value) is not None


def reported_claims(posted: Sequence[str]) -> tuple[frozenset[str], bool]:
    """Reported ids not read from a row, as claims: the ids, and whether they hold.

    Like a row's claims they only restrict, and one that is not a node id holds
    comment grants under the GitHub rules.
    """
    ids = normalize_posted_comment_ids(list(posted))
    return frozenset(ids), any(not is_node_id(value) for value in ids)


def unresolved_claims(task: TicketTask) -> tuple[str, ...]:
    """The claims not in node-id form that no lookup has settled yet."""
    return tuple(
        claim.comment_id
        for claim in task.posted_comments
        if not is_node_id(claim.comment_id) and not claim.looked_up
    )


def claim_hold(task: TicketTask) -> bool:
    """Whether an unresolved claim holds comment grants (GitHub rules only)."""
    return bool(unresolved_claims(task))


def has_pending_lookup(rows: Iterable[TicketTask], client: str, ticket_id: str) -> bool:
    """Whether a claim of the ticket still waits for its first settled lookup."""
    return any(
        not claim.looked_up
        for row in ticket_rows(rows, client, ticket_id)
        for claim in row.posted_comments
    )


def look_up_pending_claims(
    rows: Iterable[TicketTask], client: str, ticket_id: str
) -> None:
    """Look up the ticket's reported ids if one of them still waits.

    Runs ``gh``, so no lock may be held. The dispatch package is loaded only when
    there is something to look up: the Stop hook calls this at every turn end.
    """
    if not has_pending_lookup(rows, client, ticket_id):
        return
    from cw.dispatch.claimed_comments import resolve_ticket_claims

    resolve_ticket_claims(client, ticket_id)


def ticket_rows(
    rows: Iterable[TicketTask], client: str, ticket_id: str
) -> list[TicketTask]:
    """The rows of one ``(client, ticket_id)``."""
    return [r for r in rows if r.client == client and r.ticket_id == ticket_id]


def merge_claim(task: TicketTask, claim: ClaimedComment) -> None:
    """Add a copy of *claim* to *task*, or OR its flags into the one held."""
    held = next(
        (c for c in task.posted_comments if c.comment_id == claim.comment_id), None
    )
    if held is None:
        task.posted_comments.append(claim.model_copy())
        return
    held.looked_up = held.looked_up or claim.looked_up
    held.no_match = held.no_match or claim.no_match
    held.unmarked_reported = held.unmarked_reported or claim.unmarked_reported


def carry_posted_comments(rows: Iterable[TicketTask], task: TicketTask) -> None:
    """Merge the claims of every row of *task*'s ticket into *task*. Pure."""
    for row in ticket_rows(rows, task.client, task.ticket_id):
        if row is task:
            continue
        for claim in row.posted_comments:
            merge_claim(task, claim)


def spread_posted_comments(rows: Iterable[TicketTask], task: TicketTask) -> bool:
    """Carry the ticket's claims into *task*'s sibling rows; True if any changed.

    A sibling can be the row that runs next, and without the claims it would
    read the reported comment as operator text. The caller holds
    ``dev_queue_lock`` and saves.
    """
    group = ticket_rows(rows, task.client, task.ticket_id)
    changed = False
    for sibling in group:
        if sibling is task:
            continue
        before = [claim.model_copy() for claim in sibling.posted_comments]
        carry_posted_comments(group, sibling)
        changed = changed or sibling.posted_comments != before
    return changed


def union_posted_comments(
    task: TicketTask, result: Mapping[str, object] | None, *, session_id: str
) -> bool:
    """Add *result*'s reported ids to *task*; True if any was new.

    The first writer of an id wins. ``task.stage`` is stamped, so call this
    before the row advances. A reported post failure is logged, never acted on:
    it does not block a stage. No I/O: the caller holds the lock and saves.
    """
    if result is None:
        return False
    reason = normalize_post_failure_reason(result.get("post_failure_reason"))
    if reason is not None:
        _log.warning(
            "session %s reported a failed post ticket_id=%s reason=%s",
            session_id,
            task.ticket_id,
            reason,
        )
    known = claimed_ids(task)
    added = [
        ClaimedComment(comment_id=value, session_id=session_id, stage=task.stage)
        for value in normalize_posted_comment_ids(result.get("posted_comment_ids"))
        if value not in known
    ]
    task.posted_comments.extend(added)
    return bool(added)


def store_result_claims(
    rows: Iterable[TicketTask],
    task: TicketTask,
    result: Mapping[str, object],
    *,
    session_id: str | None,
) -> None:
    """Keep *result*'s reported ids on *task* and its sibling rows.

    For a route that moves a row off a result it already holds the lock for.
    Call before the row advances. No I/O: the caller saves.
    """
    union_posted_comments(task, result, session_id=session_id or "")
    spread_posted_comments(rows, task)


def _row_for_session(
    store: DevQueueStore, ticket_id: str, session: Session
) -> TicketTask | None:
    """The newest row *session* owns, else the ticket's row for its client."""
    from cw.dev_queue.crud import _find_ticket

    owned = [
        t
        for t in store.tasks
        if t.ticket_id == ticket_id and t.session_id == session.id
    ]
    if owned:
        return max(owned, key=lambda t: t.created_at)
    try:
        return _find_ticket(store, ticket_id, session.client, warn=False)
    except CwError:
        return None


def _store_report(
    store: DevQueueStore,
    row: TicketTask,
    report: Mapping[str, object],
    *,
    session_id: str,
) -> None:
    """Put *report*'s ids on *row* and its siblings; save only a change.

    The caller holds ``dev_queue_lock``.
    """
    from cw.dev_queue.storage import save_dev_queue

    changed = union_posted_comments(row, report, session_id=session_id)
    if spread_posted_comments(store.tasks, row) or changed:
        save_dev_queue(store)


def record_posted_comments(
    ticket_id: str, session: Session, sentinel: AutoDevResult | BlockedResult
) -> None:
    """Store the ids *sentinel* reports, whatever its route decides later.

    Takes its own ``dev_queue_lock``, before the routing one: the router does
    not save a row it refuses, and a refused result's comments were posted all
    the same. No lock is taken when there is nothing to record; a
    ``BlockedResult`` never validated, so it reports nothing.
    """
    if not isinstance(sentinel, AutoDevResult):
        return
    if not sentinel.posted_comment_ids and sentinel.post_failure_reason is None:
        return
    from cw.dev_queue.storage import dev_queue_lock, load_dev_queue

    with dev_queue_lock():
        store = load_dev_queue()
        row = _row_for_session(store, ticket_id, session)
        if row is None:
            _log.warning(
                "posted comment ids not stored: no row ticket_id=%s session_id=%s"
                " ids=%s",
                ticket_id,
                session.id,
                ",".join(sentinel.posted_comment_ids),
            )
            return
        _store_report(
            store, row, sentinel.model_dump(mode="json"), session_id=session.id
        )


def record_reported_comments(
    ticket_id: str, client: str, report: Mapping[str, object], *, session_id: str
) -> str | None:
    """Store the ids a command's review session reported on the ticket's rows (#4702).

    For ``cw review confirm`` and ``delta-confirm``, whose session has no stage
    result to route. *report* carries ``posted_comment_ids`` and
    ``post_failure_reason``. Best effort: the review already ran, so a failure to
    store is logged and returned as one line naming the ids, never raised.
    ``None`` when nothing was lost. No lock is taken when nothing was reported.
    """
    ids = normalize_posted_comment_ids(report.get("posted_comment_ids"))
    if not ids and normalize_post_failure_reason(report.get("post_failure_reason")) is (
        None
    ):
        return None
    from cw.dev_queue.crud import _find_ticket
    from cw.dev_queue.storage import dev_queue_lock, load_dev_queue

    try:
        with dev_queue_lock():
            store = load_dev_queue()
            row = _find_ticket(store, ticket_id, client)
            _store_report(store, row, report, session_id=session_id)
    except (OSError, CwError, ValueError) as exc:
        error = f"{type(exc).__name__}: {redact(' '.join(str(exc).split()))}"
        _log.warning(
            "posted comment ids not recorded ticket_id=%s session_id=%s ids=%s: %s",
            ticket_id,
            session_id,
            ",".join(ids),
            error,
        )
        if ids:
            return (
                "posted comment ids not recorded on the dev-queue row: "
                f"{', '.join(ids)} ({error})"
            )
    return None


def _id_and_body(comment: SnapshotComment | Mapping[str, object]) -> tuple[str, str]:
    if isinstance(comment, Mapping):
        return str(comment.get("id") or ""), str(comment.get("body") or "")
    return comment.id, comment.body


def _emit_unmarked(row: TicketTask, claim: ClaimedComment) -> bool:
    """Record ``ticket.claimed_comment_unmarked``; False when it was not stored."""
    try:
        record_event(
            OrchestratorEventType.TICKET_CLAIMED_COMMENT_UNMARKED,
            {
                "client": row.client,
                "ticket_id": row.ticket_id,
                "comment_id": claim.comment_id,
                "session_id": claim.session_id,
            },
            correlation_id=row.ticket_id,
        )
    except (CwError, OSError):
        _log.warning(
            "ticket.claimed_comment_unmarked event not recorded ticket_id=%s"
            " comment_id=%s",
            row.ticket_id,
            claim.comment_id,
        )
        return False
    return True


def report_unmarked(
    rows: Sequence[TicketTask],
    comments: Iterable[SnapshotComment | Mapping[str, object]],
) -> bool:
    """Record one event per claimed comment that lacks the agent marker.

    *rows* are all rows of one ticket. The flag is set on every row holding the
    id, so a sibling never reports it again. True when a flag changed; the
    caller holds ``dev_queue_lock`` and saves.
    """
    unmarked = {
        comment_id
        for comment_id, body in map(_id_and_body, comments)
        if comment_id and not is_agent_authored(body)
    }
    by_id: dict[str, list[tuple[TicketTask, ClaimedComment]]] = {}
    for row in rows:
        for claim in row.posted_comments:
            by_id.setdefault(claim.comment_id, []).append((row, claim))
    changed = False
    for comment_id, holders in by_id.items():
        if comment_id not in unmarked:
            continue
        if any(claim.unmarked_reported for _, claim in holders):
            continue
        if not _emit_unmarked(*holders[0]):
            continue
        for _, claim in holders:
            claim.unmarked_reported = True
        changed = True
    return changed
