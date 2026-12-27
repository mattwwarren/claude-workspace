"""Daemon-spawn lifecycle commands (``spawn`` group: create/close/complete)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, cast, get_args

import click

from cw._flock import operator_close_lock_wait_seconds
from cw.auto_dev_result import Status
from cw.cli._base import handle_errors, main
from cw.config import (
    get_client,
    load_effective_clients,
    load_state,
    save_state,
    sessions_lock,
)
from cw.dev_queue import (
    _find_ticket,
    cancel_task_for_session,
    dev_queue_lock,
    load_dev_queue,
    requeue_ticket,
    running_task_for_session,
)
from cw.dispatch import _DISPATCH_CONSUMER, _apply_events_to_store
from cw.dispatch.loop import read_pending_completions
from cw.events import advance_cursor, record_event
from cw.exceptions import CwError, RequeueStateError
from cw.history import record_event as record_history_event
from cw.models import (
    ClientConfig,
    CompletionReason,
    OrchestratorEvent,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
    Stage,
)
from cw.native_daemon import NativeDaemonClient, get_native_daemon_client
from cw.orchestrator_session import remove_orchestrator_config
from cw.reconcile import ticket_id_for_session
from cw.reconcile.emitted_result import route_emitted_result
from cw.reconcile.session_close import record_operator_close
from cw.session_event_vocabulary import OPERATOR_CLOSE_DETAIL
from cw.spawn import spawn_create_impl
from cw.spawn_hooks import remove_main_checkout_hook_files
from cw.stage_stops import STOP_KEYS, resolve_stage_gate

if TYPE_CHECKING:
    from cw.models import ReapReason, Session

logger = logging.getLogger(__name__)

_SPAWN_CLOSE_COMMAND = "cw spawn close"
_MONOLITH_COMMAND = "/auto-dev"
_STOP_BOUNDARY_NAMES = {Stage.IMPL: "implementation", Stage.REVIEW: "review"}


def _spawn_create_impl(
    *,
    client: ClientConfig,
    worktree: Path,
    prompt_file: Path,
    label: str | None,
    headless: bool = False,
    native_daemon: NativeDaemonClient | None = None,
) -> str:
    """Create a daemon-spawned session.

    Separated from the Click command so tests can inject a fake daemon
    client directly. Reads the prompt from disk at this CLI boundary and
    inlines it into the spawn — keeping all file IO at the user-facing
    edge. Delegates the actual spawn to :func:`cw.spawn.spawn_create_impl`.

    Returns the new session's ID.
    """
    return spawn_create_impl(
        client=client,
        worktree=worktree,
        prompt=prompt_file.read_text(encoding="utf-8"),
        label=label,
        headless=headless,
        native_daemon=native_daemon,
    )


def _refuse_monolith_past_stops(client: ClientConfig, prompt_file: Path) -> None:
    """Refuse an ``/auto-dev`` monolith prompt when a lane has a stage stop (#4420).

    The monolith runs every stage in one session, so there is no hand-over at
    which cw could hold it. Only the prompt's first word counts, and only
    ``impl_gate`` and ``review_gate``: the older finalize gates never refuse.
    """
    configured = [
        f"lane '{lane.name}' stops before {_STOP_BOUNDARY_NAMES[stage]}"
        f" ({key}: manual, from {gate.source})"
        for lane in client.effective_lanes
        for stage, key in STOP_KEYS.items()
        if (gate := resolve_stage_gate(client, lane.name, stage)).value is not None
    ]
    if not configured:
        return
    words = prompt_file.read_text(encoding="utf-8").split(maxsplit=1)
    if not words or words[0] != _MONOLITH_COMMAND:
        return
    msg = (
        f"Refusing to spawn the {_MONOLITH_COMMAND} monolith for client"
        f" '{client.name}': it runs every stage in one session, so cw cannot hold"
        f" it at a stop. Configured: {'; '.join(configured)}. To run one stage, put"
        " `/auto-dev-plan <ticket> --headless` in the prompt file. Or run"
        f" `cw dev-queue add <ticket> -c {client.name} --lane <lane>` and release"
        f" each stop with `cw dev-queue approve <ticket> -c {client.name}`, or"
        " remove the stop from the configuration. Interactive /auto-dev is outside"
        " cw's control; these stops do not apply to it."
    )
    raise CwError(msg)


def _staged_route_ticket_id(sess: Session) -> str | None:
    """Ticket whose row *sess*'s staged result should route to, or None (#2704).

    Row-first: the RUNNING row the session owns (the lookup
    ``cancel_task_for_session`` uses), then the ticket the auto-dev session name
    encodes. Row-first is load-bearing: a fixture session whose name carries no
    ``auto-dev/`` prefix resolves only through its row. A parked row (BLOCKED_ON_USER
    or AWAITING_OPERATOR_SIGNOFF) still carrying the session id is reached through
    the name-derived ticket, which ``_apply_sentinel_to_task``'s #918/#990 rescue
    arm then re-finds under ``dev_queue_lock``.
    """
    task = running_task_for_session(load_dev_queue(), sess.id)
    if task is not None:
        return task.ticket_id
    return ticket_id_for_session(sess.name)


def _route_staged_emit_result(sess: Session) -> bool:
    """Route *sess*'s staged ``cw result emit`` result on ``cw spawn close`` (#2704).

    Delegates to the shared :func:`~cw.reconcile.emitted_result.route_emitted_result`
    primitive that the dead-process harvest also uses. Returns True when the row
    is dispositioned by that result -- routed, or already landed terminal -- so
    the caller must NOT also cancel it. Returns False (the caller cancels) on the
    four cases the operator close keeps as its own policy:

    - nothing staged, the staged dict reconstructs into neither sentinel arm, or
      no ticket resolves (``complete_unrouted=False`` and ``ticket_id=None``);
    - the result was already consumed by a #2458 partial route
      (``complete_unrouted=False``): a RUNNING row still bound to the session is
      the #317 guard against ``revert_completed_silent_tasks``, so it is cancelled;
    - a stage mismatch (``page=None``): the page's recovery text is
      ``cw spawn close`` itself, and latching a session about to be COMPLETED is
      pointless, so the row is cancelled rather than paged;
    - the shared authority refuses the route for any other reason.

    Differences from the harvest policy that were adopted and now share code:
    parked-row rescue, a BlockedResult landing the row FAILED (completes), and
    the already-terminal race-miss record. See ``docs/session-disposition.md``.

    The row is resolved via a lock-free read; ``_apply_sentinel_to_task``
    re-resolves it under ``dev_queue_lock``. Called under ``sessions_lock``, the
    same ``sessions_lock`` -> ``dev_queue_lock`` nesting ``signal_stop`` already
    uses (ADR-0019).
    """
    disposition = route_emitted_result(
        sess,
        ticket_id=_staged_route_ticket_id(sess),
        complete_unrouted=False,
        page=None,
    )
    return disposition is not None and disposition.complete


def _spawn_close_impl(
    *,
    session_id: str,
    native_daemon: NativeDaemonClient | None = None,
    surface_already_stopped: bool = False,
    lock_timeout_s: float | None = None,
    audit_command: str | None = None,
    reap_reason: ReapReason | None = None,
) -> None:
    """Close a daemon-spawned session.

    Stop the worker through the native daemon client. Tests can inject a client.

    ``surface_already_stopped`` (#2517): the caller already stopped the
    worker and confirmed it left the roster (or proved there is none), so the
    post-lock stop is skipped -- no second stop, no client resolved. The
    cancel/route step and the COMPLETED stamp are unchanged.

    *lock_timeout_s* (#2694) bounds the sessions-lock wait (``None``: the
    env-or-60 s default); a held lock raises
    :class:`~cw.exceptions.SessionsLockTimeoutError` naming the recorded
    holder and nothing is closed. *audit_command* names the operator command
    whose close is audited after the state save; ``None`` records nothing.

    *reap_reason* (#2708) is stamped on the session beside the COMPLETED
    stamp when given, so a named ``cw doctor --reap --routed-session-id``
    close keeps ``reap_reason=routed_result_stranded``; ``None`` leaves the
    recorded value unchanged.

    The session's per-session orchestrator delivery config, if any, is
    removed after the lock releases, and so are cw's own hook and context files
    (#3967) when the session is homed on the client's main checkout and the
    context file still names it. A dispatch worker's worktree is left alone.
    """
    surface_to_stop: str | None = None
    closed: tuple[Session, SessionStatus] | None = None
    # Why not mutate_state: cancel_task_for_session / _route_staged_emit_result
    # take dev_queue_lock inside the sessions_lock window (criterion 2: no
    # dual-lock).
    # bounded=True (#2491): operator recovery command with no side effect
    # before the lock, so a held lock must fail fast, not hang the recovery.
    with sessions_lock(bounded=True, timeout_s=lock_timeout_s):
        state = load_state()
        sess = state.find_by_name_or_id(session_id)
        if sess is None:
            msg = f"Session '{session_id}' not found."
            raise CwError(msg)
        resolved_id = sess.id
        if sess.status == SessionStatus.COMPLETED:
            # #2480: an already-completed session's daemon surface may still be
            # sitting live in the roster (the Stop hook's rescued=None bail, or
            # any other completion path that never called daemon.stop()) --
            # occupying the ticket's worktree forever and blocking
            # re-dispatch. Stop it (idempotent: NativeDaemonClient.stop()
            # swallows a missing/already-gone surface) instead of refusing the
            # close outright, so a second `cw spawn close` genuinely clears the
            # leak rather than erroring on the very case it exists to fix.
            if sess.surface_ref is not None:
                surface_to_stop = sess.surface_ref
        else:
            if sess.surface_ref is not None:
                surface_to_stop = sess.surface_ref

            # For DAEMON sessions, a staged `cw result emit` result is routed
            # first through the shared route_emitted_result primitive (#2458,
            # #2704): cancelling would throw away validated work and force a
            # manual `requeue --from-cancelled`. That route also reaches a parked
            # row (BLOCKED_ON_USER / AWAITING_OPERATOR_SIGNOFF) still carrying
            # the session id, for an auto-dev-named session (the ticket comes
            # from the name when no RUNNING row matches), and records a
            # SENTINEL_RACE_MISS when the row is already terminal under it.
            # Only when nothing is staged, the dict does not reconstruct, no
            # ticket resolves, the result was already consumed, the stage
            # mismatches (close does not page), or the route is otherwise
            # refused, atomically cancel any RUNNING TicketTask that owns this
            # session (#317) so revert_completed_silent_tasks cannot revert it to
            # PENDING and the dispatcher cannot re-spawn the ticket in the same
            # tick.
            if not _route_staged_emit_result(sess):
                cancel_task_for_session(sess.id)

            closed = (sess, sess.status)
            sess.status = SessionStatus.COMPLETED
            sess.completed_at = datetime.now(UTC)
            sess.completed_reason = CompletionReason.USER
            sess.reap_reason = reap_reason or sess.reap_reason
            save_state(state)

    # #3170: an orchestrator-start session's per-session delivery config
    # is keyed on its cw id. Removed on every close, re-close included; a no-op
    # for any other session, and a failure is logged, never raised.
    remove_orchestrator_config(resolved_id)
    # #3967: a legacy session homed on the main checkout left cw's files there, and
    # its Stop hook runs for every session in that checkout. Runs on re-close too.
    remove_main_checkout_hook_files(sess)

    # daemon.stop is best-effort and slow (up to 10s), so it runs after the lock
    # releases (#2547, mirrors signal_stop / done_session). A raise leaves the
    # state already stamped; a repeat close retries just the stop (#2480).
    try:
        if closed is not None and audit_command is not None:
            record_operator_close(
                closed[0],
                command=audit_command,
                prior_status=closed[1],
                ticket_id=ticket_id_for_session(closed[0].name) or "",
                details={
                    "claude_session_id": closed[0].claude_session_id or "",
                    "started_at": closed[0].started_at.isoformat(),
                },
                detail=OPERATOR_CLOSE_DETAIL,
                record=record_history_event,
            )
    finally:
        if surface_to_stop is not None and not surface_already_stopped:
            (native_daemon or get_native_daemon_client()).stop(surface_to_stop)


def _spawn_close_requeue_impl(
    *,
    session_id: str,
    ticket_id: str | None,
    client: str | None,
    closed_session_id: str | None = None,
) -> None:
    """Requeue a just-closed session's ticket back to PENDING (``--requeue``).

    Folds ``cw dev-queue requeue ... --from-cancelled`` into ``cw spawn
    close``. No-ops with a message if no ticket_id resolves from the session
    name. Handles the cancelled_row_restore concierge race (#1889): a
    concierge tick may have already landed the row on PENDING/RUNNING in the
    window between :func:`_spawn_close_impl`'s cancel and the
    :func:`requeue_ticket` call below — one fresh read tells us whether
    that's what happened, or whether this is a genuine state problem that
    should propagate. Separated from the Click command so tests can call it
    directly.

    *closed_session_id* (the resolved ``Session.id``) is exempted from
    ``requeue_ticket``'s live-session guard (#2275), since its roster entry
    may lag the close. Any *other* live session for the ticket still raises
    ``RequeueLiveSessionError``, which propagates to ``handle_errors`` -- as
    does its ``RequeueRosterUnreadableError`` subclass: an unreadable roster
    cannot rule out a live session the exemption does not name, so the close
    lands but the requeue is refused.
    """
    if ticket_id is None or client is None:
        click.echo(
            f"--requeue: no ticket_id resolved from session '{session_id}';"
            " --requeue is a no-op."
        )
        return

    try:
        result = requeue_ticket(
            ticket_id,
            client,
            allow_regress=False,
            from_cancelled=True,
            ignore_session_ids=(
                frozenset({closed_session_id}) if closed_session_id else frozenset()
            ),
        )
    except RequeueStateError:
        store = load_dev_queue()
        task = _find_ticket(store, ticket_id, client)
        if task.status in (QueueItemStatus.PENDING, QueueItemStatus.RUNNING):
            logger.info(
                "spawn_close_requeue_race_resolved: ticket_id=%s client=%s status=%s",
                ticket_id,
                client,
                task.status.value,
            )
            click.echo(
                f"Ticket '{ticket_id}' already {task.status.value};"
                " --requeue is a no-op."
            )
            return
        raise
    else:
        record_event(
            OrchestratorEventType.TICKET_REQUEUED,
            {
                "ticket_id": ticket_id,
                "client": client,
                "from_stage": result["from_stage"],
                "to_stage": result["to_stage"],
                "reason": "spawn_close_requeue",
                "regressed": result["regressed"],
            },
        )
        click.echo(
            f"Requeued {ticket_id} ({client}):"
            f" {result['from_stage']} -> {result['to_stage']} (PENDING)"
        )


@main.group(invoke_without_command=True)
@click.option("--client", "-c", default=None, help="Client name.")
@click.option("--worktree", "-w", default=None, help="Worktree path.")
@click.option("--prompt-file", "-f", default=None, help="Path to prompt file.")
@click.option("--label", "-l", default=None, help="Session label (default: daemon).")
@click.option(
    "--headless",
    is_flag=True,
    default=False,
    help=(
        "Mark the session as headless in cw-context.json: the Stop hook then "
        "requires an AUTO_DEV_RESULT sentinel before it marks the session "
        "COMPLETED, and defers indefinitely without one (ADR-0014: there is no "
        "wall-clock budget and no timeout transition). Use only when the "
        "prompt invokes /auto-dev --headless or another skill that emits the "
        "sentinel contract; omit it for a prompt that emits no sentinel, or "
        "the session never reaches a terminal state."
    ),
)
@click.pass_context
@handle_errors
def spawn(
    ctx: click.Context,
    client: str | None,
    worktree: str | None,
    prompt_file: str | None,
    label: str | None,
    headless: bool,
) -> None:
    """Spawn a daemon-managed Claude session or manage spawned sessions.

    When called directly (not via a subcommand), spawns a new session:

    \b
      cw spawn --client my-client --worktree /path/to/worktree --prompt-file prompt.txt

    Subcommands:
      close  Close a spawned session by session ID.
    """
    if ctx.invoked_subcommand is not None:
        return

    # Invoked as `cw spawn --client ...` (top-level create)
    missing: list[str] = []
    if client is None:
        missing.append("--client")
    if worktree is None:
        missing.append("--worktree")
    if prompt_file is None:
        missing.append("--prompt-file")
    if missing:
        opts = ", ".join(missing)
        msg = f"Missing required option(s): {opts}"
        raise CwError(msg)

    # At this point client/worktree/prompt_file are guaranteed non-None
    # (the `if missing` guard above raised CwError if any were absent).
    client_config = get_client(cast("str", client))
    _refuse_monolith_past_stops(client_config, Path(cast("str", prompt_file)))
    session_id = _spawn_create_impl(
        client=client_config,
        worktree=Path(cast("str", worktree)),
        prompt_file=Path(cast("str", prompt_file)),
        label=label,
        headless=headless,
    )
    click.echo(session_id)


@spawn.command(name="close")
@click.argument("session_id")
@click.option(
    "--confirmed-dead",
    is_flag=True,
    default=False,
    help=(
        "Assert the session is already terminal (no process, no worktree "
        "activity, no recent events). Purely a permission-system marker — it "
        "changes no behavior. Place it BEFORE the session id "
        "(cw spawn close --confirmed-dead <id>) so an allowlist rule like "
        "Bash(cw spawn close --confirmed-dead*) can match while a bare "
        "cw spawn close <id> stays gated by the auto-mode classifier."
    ),
)
@click.option(
    "--requeue",
    is_flag=True,
    default=False,
    help=(
        "After closing, also requeue the session's ticket back to PENDING at "
        "its current stage (folds `cw dev-queue requeue ... --from-cancelled` "
        "into this one command). No-ops with a message if no ticket_id "
        "resolves from the session name. Same caveat as --from-cancelled: "
        "accepts a CANCELLED row regardless of why it was cancelled -- check "
        "`cw dev-queue show <T> -c <CLIENT>` / event history first if the "
        "ticket may have been deliberately cancelled. Redundant with the "
        "cancelled_row_restore "
        "concierge recipe when concierge_enabled: true and the worktree has "
        "committed work ahead of base (see docs/dispatch-runbook.md §7/§11.1) "
        "-- safe to pass either way, since a concierge tick that already "
        "landed the row on PENDING/RUNNING first is treated as success here, "
        "not an error."
    ),
)
@handle_errors
def spawn_close(session_id: str, confirmed_dead: bool, requeue: bool) -> None:
    """Close a spawned session by session ID.

    Stops the session via the native daemon and marks it as COMPLETED.

    Waits at most 5s for the sessions lock (less if CW_SESSIONS_LOCK_TIMEOUT_S
    is lower); if another cw process still holds it, exits 1 naming the
    recorded holder and closes nothing. Re-run it once the holder is gone.

    \b
    Example:
      cw spawn close abc12345
      cw spawn close --confirmed-dead abc12345  # flag first for allowlist match
      cw spawn close --confirmed-dead --requeue abc12345  # + requeue its ticket
    """
    del confirmed_dead  # permission-prefix token only; not forwarded to impl

    # Read-only per ADR-0005: resolve ticket_id/client from state *before*
    # _spawn_close_impl runs, so the requeue orchestration below has what it
    # needs without re-deriving it from a session that's already COMPLETED.
    ticket_id: str | None = None
    client: str | None = None
    closed_session_id: str | None = None
    if requeue:
        state = load_state()
        sess = state.find_by_name_or_id(session_id)
        if sess is not None:
            ticket_id = ticket_id_for_session(sess.name)
            client = sess.client
            closed_session_id = sess.id

    _spawn_close_impl(
        session_id=session_id,
        lock_timeout_s=operator_close_lock_wait_seconds(),
        audit_command=_SPAWN_CLOSE_COMMAND,
    )
    click.echo(f"Closed session: {session_id}")

    if requeue:
        _spawn_close_requeue_impl(
            session_id=session_id,
            ticket_id=ticket_id,
            client=client,
            closed_session_id=closed_session_id,
        )


def _spawn_complete_impl(
    *,
    session_id: str,
    status: str,
    ticket_id: str | None,
    force: bool,
    native_daemon: NativeDaemonClient | None = None,
) -> None:
    """Complete a daemon-spawned session atomically.

    Performs three steps in sequence:
    1. Records a session.completed event
    2. Applies it to the dev queue inline (under dev_queue_lock)
    3. Closes the session

    Separated from the Click command so tests can inject the daemon client
    directly.
    """
    event: OrchestratorEvent | None = None
    # Why not mutate_state: dev_queue_lock nested inside the sessions_lock
    # window (criterion 2: no dual-lock).
    # bounded=True (#2491): operator recovery command; the lock is taken before
    # any event is recorded or queue write, so a timeout is a clean retry.
    with sessions_lock(bounded=True):
        state = load_state()
        sess = state.find_by_name_or_id(session_id)
        if sess is None:
            msg = f"Session '{session_id}' not found."
            raise CwError(msg)

        if sess.status == SessionStatus.COMPLETED:
            if not force:
                msg = (
                    f"Session '{session_id}' is already completed."
                    " Use --force to no-op."
                )
                raise CwError(msg)
            # --force no-op: falls through to the shared post-lock stop (#2480).
        else:
            effective_ticket_id = ticket_id or ticket_id_for_session(sess.name)

            payload: dict[str, object] = {
                "session_id": sess.id,
                "client": sess.client,
                "crashed": False,
                "status": status,
                **({"ticket_id": effective_ticket_id} if effective_ticket_id else {}),
            }

            # bounded=True (#2501): taken before the event is recorded or the
            # queue written, so a timeout is a clean retry. It holds
            # sessions_lock while it waits (each bounded lock waits up to the
            # timeout on its own).
            with dev_queue_lock(bounded=True):
                store = load_dev_queue()

                # Guard: queue task already COMPLETED (inside lock — authoritative)
                if effective_ticket_id:
                    for task in store.tasks:
                        if (
                            task.ticket_id == effective_ticket_id
                            and task.status == QueueItemStatus.COMPLETED
                        ):
                            already_done_task_msg = (
                                f"Queue task for '{effective_ticket_id}'"
                                " is already COMPLETED."
                                " Use 'cw spawn close' to close the session only."
                            )
                            raise CwError(already_done_task_msg)

                # Step 1: Record event (the leaf inbox lock nests here, ADR-0019)
                event = record_event(OrchestratorEventType.SESSION_COMPLETED, payload)

                # Step 2: Apply to queue
                _apply_events_to_store(store, [event], clients=load_effective_clients())

                # Step 3: Close session state
                sess.status = SessionStatus.COMPLETED
                sess.completed_at = datetime.now(UTC)
                if sess.completed_reason is None:
                    sess.completed_reason = CompletionReason.USER
                save_state(state)

    # Advance cursor after the lock (advance_cursor takes the leaf inbox lock).
    # Only when this event is the first pending one: an earlier event the
    # pre-lock sweep held back (#2994) must not be skipped by the cursor. An
    # empty pending list means a consume tick already moved past this event.
    if event is not None:
        pending = read_pending_completions()
        if pending and pending[0].id == event.id:
            advance_cursor(_DISPATCH_CONSUMER, event.id)

    # daemon.stop outside lock — best-effort, slow (up to 10s timeout)
    if sess.surface_ref is not None:
        (native_daemon or get_native_daemon_client()).stop(sess.surface_ref)


@spawn.command(name="complete")
@click.argument("session_id")
@click.option(
    "--status",
    "status",
    required=True,
    type=click.Choice(list(get_args(Status))),
    help="Outcome status to record (every value in auto_dev_result.Status).",
)
@click.option(
    "--ticket-id",
    default=None,
    help=(
        "Ticket ID; inferred from session name via ticket_id_for_session() if omitted."
    ),
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help=(
        "If session is already COMPLETED, silently succeed (no-op) instead of erroring."
    ),
)
@handle_errors
def spawn_complete(
    session_id: str,
    status: str,
    ticket_id: str | None,
    force: bool,
) -> None:
    """Complete a daemon-spawned session, recording its outcome atomically.

    Records a session.completed event, applies it to the dev queue, and
    closes the session in one atomic operation. Replaces the three-command
    manual recovery sequence used when sessions are stuck.

    \b
    Example:
      cw spawn complete abc12345 --status shipped
      cw spawn complete abc12345 --status blocked --ticket-id GEN-42
    """
    _spawn_complete_impl(
        session_id=session_id,
        status=status,
        ticket_id=ticket_id,
        force=force,
    )
    click.echo(f"Completed session: {session_id} (status={status})")
