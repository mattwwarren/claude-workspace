"""``cw session send`` -- queue an operator message for a session (#2212).

Attaches to the existing ``session`` group defined in
:mod:`cw.cli.session_inspect`, the way :mod:`cw.cli.session_prune` does,
rather than living inside it: that module's docstring scopes it to
inspection, and ``send`` is a mutation.

Exit-code contract: **exit 0 whenever the message was durably queued**, even
when the resume trigger declines or fails. Queuing, not delivery, is this
command's reliability bar -- and a gate refusal is routine (a live session,
which cw does not interrupt, or a session parked for a reason a message cannot
clear, #2287), so treating it as an error would make the command look broken on
every such attempt. Exit 1 is reserved for failures
where nothing was queued at all: unknown session, terminal session, bad
flags, inbox write failure.

An undelivered message can still be read by an active session that runs cw's
inbox MCP server (#4606). The command says whether one is running; it never
waits for, or performs, an acknowledgement.
"""

from __future__ import annotations

import logging
from getpass import getuser
from pathlib import Path
from typing import TYPE_CHECKING

import click

from cw import session_inbox
from cw.cli._base import handle_errors
from cw.cli.session_inspect import session_group
from cw.config import load_state
from cw.events import record_event
from cw.models import TERMINAL_SESSION_STATUSES, OrchestratorEventType
from cw.session_resume_trigger import get_resume_trigger_adapter
from cw.session_retention import find_session_by_id

if TYPE_CHECKING:
    from cw.models import CwState, Session

logger = logging.getLogger(__name__)


def _resolve_body(
    message: str | None,
    message_file: Path | None,
    message_arg: str | None = None,
) -> str:
    """Return the message body, or raise a UsageError unless exactly one source.

    The sources are the positional MESSAGE (*message_arg*), ``--message`` and
    ``--message-file``.
    """
    supplied = [s for s in (message_arg, message, message_file) if s is not None]
    if len(supplied) != 1:
        msg = "Pass exactly one of MESSAGE, --message or --message-file."
        raise click.UsageError(msg)
    source = supplied[0]
    body = source.read_text() if isinstance(source, Path) else source
    body = body.strip()
    if not body:
        msg = "Message body is empty."
        raise click.UsageError(msg)
    return body


def _ambiguous_matches(state: CwState, prefix: str) -> list[Session]:
    """Return every session an id-or-claude_session_id prefix resolves to.

    ``find_session_by_id`` -> ``_find_by_prefix``
    (``session_retention.py:173-189``) returns only the *first* match, with
    no ambiguity check -- fine for its existing read/spawn-resolution
    consumers, but ``send`` is the first *mutating* one, and a colliding
    prefix would silently deliver to whichever session sorts first. Mirrors
    ``_find_by_prefix``'s own two-pass, id-then-claude_session_id field
    priority so ambiguity is judged within the same field that would decide
    the match, but returns every hit instead of stopping at one.

    Deliberately reimplemented here rather than extending the shared
    helper: ``_find_by_prefix`` has consumers outside this ticket's approved
    blast radius (``session_inspect.py`` show/list/wait/result, ``cw.spawn``,
    ``fix_agent``'s parent resolution) and changing its first-match
    semantics under them is its own ticket, not this one (GitHub #2212
    review). Scoped to the hot ``sessions.json`` state only -- unlike
    ``find_session_by_id`` this does not fall back to scanning archives,
    since a mutating command's targets are live sessions, not archived ones.

    Takes an already-loaded *state* rather than reloading, so the caller can
    reuse the same snapshot for both this check and the actual resolution
    below (``find_session_by_id(prefix, state=state)``) instead of reading
    ``sessions.json`` twice and judging ambiguity and identity against two
    different points in time (#2212 review round 4, finding 3).
    """
    id_matches = [s for s in state.sessions if s.id.startswith(prefix)]
    if id_matches:
        return id_matches
    return [
        s
        for s in state.sessions
        if s.claude_session_id and s.claude_session_id.startswith(prefix)
    ]


def _live_delivery_line(session_id: str) -> str:
    """Say whether *session_id* can read an undelivered message while active."""
    try:
        present = session_inbox.server_present(session_id)
    except OSError:
        return (
            "Live delivery: could not check for cw's session inbox server; the"
            " message stays queued."
        )
    if present:
        return (
            "Live delivery: cw's session inbox server is running for this session;"
            " the message stays undelivered until the session acknowledges it."
        )
    return (
        "Live delivery: no cw session inbox server is serving this session (load"
        " 'cw session-channel proxy' through your MCP configuration), so it cannot"
        " read the message while active."
    )


@session_group.command(name="send")
@click.argument("session_ref")
@click.argument("message_arg", required=False, default=None, metavar="[MESSAGE]")
@click.option(
    "--message",
    "-m",
    default=None,
    help="Message body, inline (same as the positional MESSAGE).",
)
@click.option(
    "--message-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Read the message body from this file instead of --message.",
)
@click.option(
    "--author",
    default=None,
    help="Audit-trail author. Defaults to the local OS username.",
)
@handle_errors
def session_send(
    session_ref: str,
    message_arg: str | None,
    message: str | None,
    message_file: Path | None,
    author: str | None,
) -> None:
    """Queue a message for one session and wake it if it is paused.

    SESSION_REF is a short session id or claude_session_id prefix.

    MESSAGE may be given positionally (cw session send <id> "text") or via
    --message / --message-file; pass exactly one.

    The message is appended to the session's durable inbox first, then a
    resume is attempted. A session that is live and mid-task is never
    interrupted or respawned: it reads the message itself, if it runs cw's
    session inbox MCP server (cw session-channel proxy, loaded through your own
    MCP configuration). A session whose task is parked for a
    reason a message cannot clear (dirty worktree, merge gate, attempt cap,
    ...) is not respawned either: only a park waiting on an operator answer
    resumes (#2287). In both cases the message still queues, and the command
    still exits 0, with the reason (naming the park's disposition) printed as
    a warning, then a line saying whether an inbox server is running.
    """
    body = _resolve_body(message, message_file, message_arg)

    # Single load, reused for both the ambiguity check and the actual
    # resolution below -- two separate reads previously judged ambiguity
    # and identity against two different snapshots, a genuine TOCTOU window
    # (#2212 review round 4, finding 3).
    state = load_state()
    candidates = _ambiguous_matches(state, session_ref)
    if len(candidates) > 1:
        ids = ", ".join(sorted(s.id for s in candidates))
        click.echo(
            f"Ambiguous session reference {session_ref!r} matches: {ids}."
            " Use a longer prefix.",
            err=True,
        )
        raise click.exceptions.Exit(1)

    # find_session_by_id's archive fallback still applies on a hot-state
    # miss, so a prefix matching only an archived terminal session still
    # gets the friendlier "will never read an inbox message" message below
    # instead of a generic "not found" (#2212 review round 4, finding 3
    # caveat).
    session = find_session_by_id(session_ref, state=state)
    if session is None:
        click.echo(f"Session not found: {session_ref}", err=True)
        raise click.exceptions.Exit(1)
    if session.status in TERMINAL_SESSION_STATUSES:
        click.echo(
            f"Session {session.name} is {session.status.value}; it will never"
            " read an inbox message.",
            err=True,
        )
        raise click.exceptions.Exit(1)

    queued = session_inbox.append_message(
        session.id, author=author or getuser(), body=body
    )
    # The message is already durably queued at this point (exit-code contract
    # above): a failure recording the observability event must not turn a
    # successfully queued message into a command failure (#2212 review
    # finding 4). handle_errors only translates CwError, so an OSError from
    # the event write would otherwise propagate uncaught.
    try:
        record_event(
            OrchestratorEventType.SESSION_MESSAGE_SENT,
            {
                "session_id": session.id,
                "session_name": session.name,
                "client": session.client,
                "message_id": queued.id,
                "author": queued.author,
            },
        )
    except OSError as exc:
        logger.warning(
            "session send: failed to record SESSION_MESSAGE_SENT event for"
            " message %s: %s",
            queued.id,
            exc,
        )
    click.echo(f"Message {queued.id} queued for session {session.id}.")

    result = get_resume_trigger_adapter().trigger(session, queued)
    if result.delivered:
        click.echo(f"Session resumed: {result.reason}")
    else:
        click.echo(f"Warning: not delivered yet — {result.reason}", err=True)
        click.echo(_live_delivery_line(session.id), err=True)
