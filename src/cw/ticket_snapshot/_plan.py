"""Plan-of-record recovery for codex IMPL (RFC 0019 T2 R13, #3712).

A row bound to cw's own copy (``plan_copy_fingerprint``, #4600) recovers from
that copy only: a failed check raises and nothing below is read. Otherwise,
when ``.cw/plan.md`` is absent on a non-repair row, IMPL recovers the approved
plan before its guards run from the outbox entry codex PLAN enqueued
(``codex-plan`` producer, ``plan-`` marker, any state including PENDING), newest
first. Only the newest entry is read: a later round that is unqueued, or posted
directly on the ticket, is not seen (bounded staleness, accepted). Its parts are
unwrapped with :func:`cw.tracker_post.unwrap_part`; the text is the redacted one
the producer enqueued. Any read or unwrap failure means "no entry". A ticket
comment is never a plan source (#4654).

Recovered text must carry the ``<!-- plan-spec-reviewed`` marker. The file is
written verbatim to ``.cw/plan.md``.

Not re-exported from :mod:`cw.ticket_snapshot`: this module imports
``cw.codex_plan._post``, whose package imports ``cw.ticket_snapshot``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Literal

from cw.codex_plan._post import PLAN_MARKER_PREFIX, PLAN_PRODUCER
from cw.codex_plan._result import PLAN_MD_RELATIVE_PATH
from cw.exceptions import CwError
from cw.gh import _PLAN_MARKER
from cw.models.repair_entry import is_adopted_repair_entry
from cw.outbox import OutboxRole, list_entries, read_parts
from cw.plan_copy import restore_plan_copy
from cw.tracker_post import unwrap_part

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import ClientConfig, TicketTask
    from cw.outbox import OutboxEntry

_log = logging.getLogger("cw.ticket_snapshot")

PlanSource = Literal["cw_copy", "outbox"]
#: The friction entry prefix IMPL records for a recovered plan.
PLAN_RECOVERED_FRICTION = "plan_recovered"


def _is_plan_entry(entry: OutboxEntry, ticket: str) -> bool:
    return (
        entry.role is OutboxRole.TICKETS
        and entry.ticket == ticket
        and entry.producer == PLAN_PRODUCER
        and entry.marker.startswith(f"{PLAN_MARKER_PREFIX}-")
    )


def _unwrap(parts: list[str]) -> str | None:
    total = len(parts)
    pieces = [unwrap_part(part, index, total) for index, part in enumerate(parts, 1)]
    if any(piece is None for piece in pieces):
        return None
    return "".join(piece for piece in pieces if piece is not None)


def _from_outbox(task: TicketTask, client: ClientConfig) -> str | None:
    """The newest ``codex-plan`` entry's text, or None ("no entry")."""
    ticket = task.ticket_id.lstrip("#")
    try:
        entries = list_entries(client.name)
        entry = next((e for e in entries if _is_plan_entry(e, ticket)), None)
        parts = read_parts(entry) if entry is not None else None
    except (CwError, OSError) as exc:
        _log.warning(
            "plan recovery: outbox unreadable ticket_id=%s error_class=%s",
            task.ticket_id,
            type(exc).__name__,
        )
        return None
    return _unwrap(parts) if parts else None


def recover_plan(
    task: TicketTask,
    client: ClientConfig,
    worktree: Path,
) -> PlanSource | None:
    """Materialize ``.cw/plan.md`` from cw's copy or the outbox.

    Returns the source used, or None when the file already exists, or when no
    copy is bound and the row is an adopted repair entry or the outbox holds no
    reviewed plan.

    Raises:
        PlanCopyRefusedError: the row is bound to a copy that failed a check.
    """
    plan_path = worktree / PLAN_MD_RELATIVE_PATH
    if plan_path.exists():
        return None
    if task.plan_copy_fingerprint is not None:
        restore_plan_copy(task, worktree)
        return "cw_copy"
    if is_adopted_repair_entry(task):
        return None
    text = _from_outbox(task, client)
    if text is None or _PLAN_MARKER not in text:
        return None
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(text, encoding="utf-8")
    _log.warning(
        "plan recovery: .cw/plan.md recovered ticket_id=%s source=outbox",
        task.ticket_id,
    )
    return "outbox"
