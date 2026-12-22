"""Dev-queue mutation commands: add, move, requeue, unblock, remove, cancel,
clear, prune. See ``approve.py`` for the ``approve`` command."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Literal

import click
from pydantic import ValidationError

from cw.cli._base import handle_errors
from cw.cli._worker_guard import in_dispatch_worker
from cw.cli.config_stops import fewer_stops_warning
from cw.cli.routed_orphan_close import close_routed_result_sessions_for_ticket
from cw.config import get_client, load_orchestrator_config, load_state
from cw.dev_queue import (
    add_ticket,
    cancel_ticket,
    classify_requeue_live_session_error,
    drain_held_tickets,
    is_pending_requeue_noop,
    move_ticket,
    precheck_requeue,
    remove_ticket,
    requeue_ticket,
    resolve_client,
    unblock_ticket,
)
from cw.dev_queue.crud import build_queued_task, emit_ticket_enqueued
from cw.dev_queue.refusal import removal_loss_summary
from cw.events import record_event
from cw.exceptions import LockTimeoutError, RequeueLiveSessionError
from cw.models import (
    DEFAULT_LANE,
    DEFAULT_STAGE,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
)
from cw.models.operator_constraint import OPERATOR_CONSTRAIN_COMMAND
from cw.models.review_feedback import ReviewFeedback
from cw.native_daemon import get_native_daemon_client
from cw.ticket_view import ViewSources

from ._adopt import adopt_requeue_recheck, run_adopt
from ._epic_base import EnqueueBase, validate_base_option
from ._group import dev_queue
from ._requeue_echo import echo_pending_noop, echo_requeue_outcome
from ._settle import (
    _raise_if_forward_requeue_settled_into_human_gate,
    settle_lagging_row,
)
from .show import echo_resulting_row

if TYPE_CHECKING:
    from cw.models import TicketTask

# Stage vocabulary shared by `dev-queue add --stage` and `dev-queue requeue
# --stage` (GitHub #1682) -- HARDEN is excluded, matching requeue's original
# precedent. A single constant keeps the two `click.Choice`s from drifting.
_STAGE_CHOICES = ("plan", "impl", "review", "finalize")


def _load_review_feedback(path: Path) -> ReviewFeedback:
    """Load one strict review-feedback JSON document without repairing it."""
    try:
        payload = path.read_bytes()
    except OSError as exc:
        detail = exc.strerror or "file is unreadable"
        msg = f"Could not read review-feedback file {path}: {detail}"
        raise click.ClickException(msg) from exc
    try:
        return ReviewFeedback.model_validate_json(payload)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        field = ".".join(str(part) for part in error["loc"]) or "payload"
        msg = f"Invalid review-feedback file {path}: {field}: {error['msg']}"
        raise click.ClickException(msg) from exc


def _report_partial_progress(
    done: list[str],
    remaining: list[str],
    *,
    done_label: str,
    remaining_label: str,
    retry_note: str,
) -> None:
    """Name the tickets a multi-ticket command finished and the ones it did not.

    A multi-ticket ``add``/``remove``/``cancel`` takes the bounded dev-queue
    lock once per ticket and stops at the first :class:`LockTimeoutError`
    (#2501): every later acquisition would wait out the same bound again (the
    #2504 fail-fast precedent). Printed only when more than one ticket was
    given; the caller re-raises the timeout so the exit is non-zero.
    """
    if len(done) + len(remaining) <= 1:
        return
    click.echo(
        f"{done_label}: {', '.join(done) or '(none)'}."
        f" {remaining_label}: {', '.join(remaining) or '(none)'}. {retry_note}",
        err=True,
    )


@dev_queue.command(name="add")
@click.argument("tickets", nargs=-1, required=True)
@click.option("--client", "-c", default=None, help="Target client name.")
@click.option("--priority", "-p", type=int, default=0, help="Priority (higher=sooner).")
@click.option(
    "--scope",
    "-s",
    "scope_hint",
    type=click.Choice(["small", "large"]),
    default=None,
    help="Scope tier hint for this ticket. Accepts 'small' or 'large'.",
)
@click.option(
    "--lane",
    "lane_name",
    default=DEFAULT_LANE,
    show_default=True,
    help="Target lane name (must be declared for the client).",
)
@click.option(
    "--signoff",
    "signoff",
    type=click.Choice(["operator"]),
    default=None,
    help=(
        "Require an explicit operator signoff before this ticket ships,"
        " overriding the lane/global default (RFC 0007 Phase 3)."
    ),
)
@click.option(
    "--hold-finalize",
    "hold_finalize",
    is_flag=True,
    default=False,
    help=(
        "Stop this ticket before an unattended finalize, overriding the"
        " lane/global default. Parks it BLOCKED_ON_USER with disposition"
        " 'finalize_gate_held'; release with `cw dev-queue approve`"
        " (RFC 0011 A3)."
    ),
)
@click.option(
    "--stage",
    "stage_override",
    type=click.Choice(_STAGE_CHOICES),
    default=None,
    help=(
        "Stage to enqueue this ticket at (default: plan). Shares the same"
        " stage vocabulary as `cw dev-queue requeue --stage` — see"
        " docs/dispatch-runbook.md for the recovery scenario this covers"
        " (GitHub #1682). A stop before the named stage refuses the command; in a"
        " dispatch worker a stop at the named stage refuses it too (ADR-0027)."
    ),
)
@click.option(
    "--adopt-pr",
    type=int,
    help=(
        "Adopt open PR N as the one TICKET, pinned to its head (RFC 0016). A green"
        " PR enters at review; a PR with a merge conflict or failing CI enters at"
        " impl with synthesized repair feedback. To supply the feedback yourself,"
        " add --stage impl and --review-feedback-file. A stop before the entry"
        " stage refuses the adoption; in a dispatch worker a stop at the entry"
        " stage refuses it too (ADR-0027)."
    ),
)
@click.option(
    "--review-feedback-file",
    type=click.Path(
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        path_type=Path,
    ),
    default=None,
    help=(
        "JSON file containing one bounded review report. Requires exactly"
        " one ticket and explicit --stage impl. With --adopt-pr it replaces the"
        " synthesized repair feedback and must name the adopted PR's repo,"
        " number and current head SHA."
    ),
)
@click.option(
    "--base",
    "base",
    default=None,
    callback=validate_base_option,
    help=(
        "Merge target for this row (default: the client's default branch)."
        " The branch must already exist on origin; cw does not create it."
        " Refused when it equals the client's default branch, or when it is"
        " over the client's epic.max_diff_lines ceiling (RFC 0020)."
        " Rows do not inherit a base from sibling rows."
    ),
)
@handle_errors
def dev_queue_add(
    tickets: tuple[str, ...],
    client: str | None,
    priority: int,
    scope_hint: str | None,
    lane_name: str,
    signoff: Literal["operator"] | None,
    hold_finalize: bool,
    stage_override: str | None,
    adopt_pr: int | None,
    review_feedback_file: Path | None,
    base: str | None,
) -> None:
    """Enqueue one or more tickets for dispatch."""
    review_feedback: ReviewFeedback | None = None
    if review_feedback_file is not None:
        if stage_override != Stage.IMPL.value:
            msg = "--review-feedback-file requires explicit --stage impl."
            raise click.UsageError(msg)
        if len(tickets) != 1:
            msg = "--review-feedback-file requires exactly one ticket ID."
            raise click.UsageError(msg)
        review_feedback = _load_review_feedback(review_feedback_file)

    config = load_orchestrator_config()
    # The flag has exactly one "on" value, so it is a boolean switch at the CLI
    # (the --post-marker shape) rather than a click.Choice like --signoff;
    # translate it to the model's Literal here, at the single call site.
    hold_finalize_value: Literal["manual"] | None = "manual" if hold_finalize else None
    # Computed once outside the per-ticket loop, matching hold_finalize_value's
    # existing pattern. Only reachable with a value already validated by
    # Click's Choice, so Stage(...) cannot raise here.
    stage_value: Stage = (
        Stage(stage_override) if stage_override is not None else DEFAULT_STAGE
    )
    sources = ViewSources()
    gate = EnqueueBase(base)
    if adopt_pr is not None:
        run_adopt(
            tickets,
            stage_override,
            resolve_client(tickets[0], config, client),
            adopt_pr,
            priority=priority,
            scope_hint=scope_hint,
            signoff=signoff,
            hold_finalize=hold_finalize_value,
            lane=lane_name,
            sources=sources,
            review_feedback=review_feedback,
            base=base,
        )
        return
    for index, ticket_id in enumerate(tickets):
        resolved = resolve_client(ticket_id, config, client)
        gate.verify(resolved)
        try:
            task = build_queued_task(
                ticket_id,
                resolved,
                lane=lane_name,
                stage=stage_value,
                priority=priority,
                scope_hint=scope_hint,
                signoff=signoff,
                hold_finalize=hold_finalize_value,
                review_feedback=review_feedback,
                base_branch=base,
            )
        except ValidationError as exc:
            msg = f"Invalid ticket '{ticket_id}': {exc.errors()[0]['msg']}"
            raise click.ClickException(msg) from exc
        try:
            # bounded=True (#2501): operator command; only read-only client
            # resolution and model validation precede the dev-queue lock.
            inserted = add_ticket(
                task, bounded=True, operator_release=not in_dispatch_worker()
            )
        except LockTimeoutError:
            _report_partial_progress(
                list(tickets[:index]),
                list(tickets[index:]),
                done_label="Enqueued or already queued",
                remaining_label="Not enqueued (lock timed out)",
                retry_note=(
                    "`cw dev-queue add` skips tickets that are already queued,"
                    " so re-running the full command is safe."
                ),
            )
            raise
        if not inserted:
            click.echo(
                f"Skipped {ticket_id} -> {resolved}: already queued"
                " (pending, running, completed, or cancelled) or parked"
                " awaiting the operator — a parked row is released with"
                " `cw dev-queue requeue` or `cw dev-queue approve`, never"
                " by re-adding (#1653)." + gate.skipped_suffix(),
                err=True,
            )
            echo_resulting_row(ticket_id, resolved, sources=sources)
            continue
        emit_ticket_enqueued(task)
        click.echo(f"Enqueued {ticket_id} -> {resolved} (priority={priority})")
        gate.note_siblings(ticket_id, resolved)
        echo_resulting_row(ticket_id, resolved, sources=sources)


@dev_queue.command(
    name="move", help="Move a ticket to a different lane and/or edit its priority."
)
@click.argument("ticket_id")
@click.option("--client", "-c", required=True, help="Client name.")
@click.option(
    "--to",
    "--lane",
    "to_lane",
    default=None,
    help="Target lane name (--lane is an alias of --to).",
)
@click.option(
    "--priority",
    "-p",
    "priority",
    type=int,
    default=None,
    help="New priority (higher=sooner). Edits a queued row's priority in place.",
)
@handle_errors
def dev_queue_move(
    ticket_id: str, client: str, to_lane: str | None, priority: int | None
) -> None:
    """Move TICKET_ID to a different lane and/or reprioritize it within CLIENT.

    At least one of --to (alias --lane) or --priority must be given. Only
    PENDING tickets can be moved or reprioritized; RUNNING and BLOCKED_ON_USER
    tasks must be resolved before lane reassignment or priority editing.
    """
    if to_lane is None and priority is None:
        msg = "Must pass --to and/or --priority (--lane is an alias of --to)."
        raise click.UsageError(msg)
    # bounded=True (#2501): operator command; nothing precedes the lock.
    result = move_ticket(
        ticket_id, client, to_lane=to_lane, priority=priority, bounded=True
    )
    if result["to_lane"] is not None:
        record_event(
            OrchestratorEventType.TICKET_MOVED,
            {
                "ticket_id": ticket_id,
                "client": client,
                "from_lane": result["from_lane"],
                "to_lane": result["to_lane"],
            },
        )
        click.echo(
            f"Moved {ticket_id} ({client}):"
            f" {result['from_lane']} -> {result['to_lane']}"
        )
    if result["to_priority"] is not None:
        record_event(
            OrchestratorEventType.TICKET_REPRIORITIZED,
            {
                "ticket_id": ticket_id,
                "client": client,
                "from_priority": result["from_priority"],
                "to_priority": result["to_priority"],
            },
        )
        click.echo(
            f"Reprioritized {ticket_id} ({client}):"
            f" {result['from_priority']} -> {result['to_priority']}"
        )
    # After both records: nothing here may cost the move its audit events.
    if result["to_lane"] is not None:
        warning = fewer_stops_warning(
            get_client(client),
            ticket_id,
            from_lane=str(result["from_lane"]),
            to_lane=str(result["to_lane"]),
        )
        if warning is not None:
            click.echo(warning, err=True)
    echo_resulting_row(ticket_id, client)


@dev_queue.command(name="requeue")
@click.argument("ticket_id")
@click.option("--client", "-c", default=None, help="Client name.")
@click.option(
    "--stage",
    "stage_override",
    type=click.Choice(_STAGE_CHOICES),
    default=None,
    help=(
        "Stage to requeue at (default: current stage). A later stage advances"
        " the ticket; an earlier stage on a parked ticket is a regress"
        " (inferred, and announced on stdout). A PENDING row changes stage in"
        " place, either direction, keeping its constraints, resolutions,"
        " priority, attempts and unproductive attempts; a forward move zeroes"
        " regress attempts, a backward one adds to them. A forward move cannot"
        " jump an earlier stop, and a dispatch worker cannot cross any stop"
        " (ADR-0027)."
    ),
)
@click.option(
    "--review-feedback-file",
    type=click.Path(
        exists=True,
        file_okay=True,
        dir_okay=False,
        readable=True,
        path_type=Path,
    ),
    default=None,
    help=(
        "Attach one bounded review report while requeueing explicitly at impl."
        " The file must be the JSON PR-review payload (repo, pr_number,"
        " reviewed_sha, captured_at, report), not Markdown; to send change text"
        f" back with no PR, record it with `{OPERATOR_CONSTRAIN_COMMAND}` and"
        " requeue with plain `--stage impl --regress`."
    ),
)
@click.option(
    "--regress",
    "regress",
    is_flag=True,
    default=False,
    help=(
        "Optional. Explicitly allow a backward --stage on a blocked ticket"
        " (e.g. review->impl). A backward --stage on a parked ticket is"
        " inferred as a regress without this flag."
    ),
)
@click.option(
    "--from-cancelled",
    "from_cancelled",
    is_flag=True,
    default=False,
    help=(
        "Allow requeuing a CANCELLED ticket back to PENDING at its current"
        " stage (e.g. after `cw spawn close --confirmed-dead` on a RUNNING"
        " row). Accepts any CANCELLED row regardless of why it was"
        " cancelled — check `cw dev-queue show <T> -c <CLIENT>` /"
        " event history first if the ticket may have been deliberately"
        " killed. See docs/dispatch-runbook.md."
    ),
)
@click.option(
    "--from-failed",
    "from_failed",
    is_flag=True,
    default=False,
    help=(
        "Allow requeuing a FAILED ticket back to PENDING at its current"
        " stage (e.g. an abandoned row whose underlying session actually"
        " completed clean). Accepts any FAILED row regardless of why it"
        " failed — check `cw dev-queue show <T> -c <CLIENT>` / event"
        " history first. See docs/dispatch-runbook.md."
    ),
)
@click.option(
    "--from-completed",
    "from_completed",
    is_flag=True,
    default=False,
    help=(
        "Allow requeuing a COMPLETED ticket back to PENDING at its current"
        " stage (e.g. a shipped PR that later went conflicting because a"
        " sibling PR in the same wave merged first). Accepts any COMPLETED"
        " row regardless of why the recovery is needed — check"
        " `cw dev-queue show <T> -c <CLIENT>` / event history first."
        " See docs/dispatch-runbook.md."
    ),
)
@click.option(
    "--reset-attempts",
    "reset_attempts",
    is_flag=True,
    default=False,
    help=(
        "Zero the unproductive-attempt counter that the attempt ceiling"
        " compares, so a row parked at attempt_cap_blocked can run again."
        " Resets only unproductive_attempts; raw attempts, lane, priority,"
        " stage and scope_hint are kept. Not applied when the row is already"
        " PENDING (that requeue is a no-op). Check the counter and ceiling"
        " with `cw dev-queue show <T> -c <CLIENT>`."
    ),
)
@click.option(
    "--repin-adopted-head",
    is_flag=True,
    help="Release an adopted_head_drift park; re-pins to a descendant head only.",
)
@handle_errors
def dev_queue_requeue(
    ticket_id: str,
    client: str | None,
    stage_override: str | None,
    review_feedback_file: Path | None,
    regress: bool,
    from_cancelled: bool,
    from_failed: bool,
    from_completed: bool,
    reset_attempts: bool,
    repin_adopted_head: bool,
) -> None:
    """Requeue a BLOCKED_ON_USER ticket back to PENDING.

    Defaults to re-running the current stage. Use --stage to advance forward;
    a backward --stage on a parked ticket is a regress (e.g. a plan-deviation
    review exit back to impl), inferred and announced on stdout, so --regress
    is optional. Use --from-cancelled to recover a CANCELLED ticket,
    --from-failed to recover a FAILED ticket, or --from-completed to recover
    a COMPLETED ticket (forward/same-stage only). Use --reset-attempts to
    clear an attempt_cap_blocked park.

    A forward --stage releases only the stop before the named stage. An
    earlier unreleased stop refuses the command and names the stage to requeue
    at. In a dispatch worker every entered stop refuses, the named stage's
    included (ADR-0027).

    A ticket that is already PENDING (with no --stage, or its own stage) is
    an idempotent no-op: it exits 0, stops nothing and records no event, and
    names any daemon-live session for the ticket on stderr. A PENDING ticket
    given another --stage changes stage in place (forward or backward),
    keeping its operator constraints, resolutions, priority, attempts and
    unproductive attempts (--reset-attempts still zeroes the latter). A forward
    move zeroes regress attempts; a backward move counts as a regress. A
    RUNNING row whose session already recorded its result is first routed the
    way the dispatch loop would (bounded wait), so the requeue sees the real
    state.

    Before requeueing, a leftover routed-result session for the ticket (its
    result already routed, never completed) is closed once its worker is
    confirmed gone from the daemon roster, because the live-session guard
    would otherwise refuse. If its background work is still draining, or the
    stop cannot be confirmed, the requeue is refused and the row is left
    untouched; re-run it once the worker is gone and the retry closes the
    session by a status flip alone. A session that an occupied row of another
    ticket still binds is left running. Any caller of this command, including
    an agent session, closes such a session.
    """
    review_feedback: ReviewFeedback | None = None
    if review_feedback_file is not None:
        if stage_override != Stage.IMPL.value:
            msg = "--review-feedback-file requires explicit --stage impl."
            raise click.UsageError(msg)
        review_feedback = _load_review_feedback(review_feedback_file)

    config = load_orchestrator_config()
    resolved = resolve_client(ticket_id, config, client)
    # One client for the orphan close, the pre-check and the requeue guard, so
    # all three read the same roster (#2517).
    daemon = get_native_daemon_client()
    outcome = settle_lagging_row(ticket_id, resolved)
    _raise_if_forward_requeue_settled_into_human_gate(outcome, stage_override)
    row = outcome.row
    # #2692: the idempotent no-op exits before the routed-orphan close and the
    # live-session guard, so it stops nothing; a live session is only named.
    if row is not None and is_pending_requeue_noop(row, stage_override, regress):
        echo_pending_noop(
            ticket_id,
            resolved,
            row.stage.value,
            daemon,
            reset_attempts_ignored=reset_attempts,
        )
        return
    recheck = adopt_requeue_recheck(row, repin_adopted_head=repin_adopted_head)
    operator_release = not in_dispatch_worker()

    def _precheck(will_close: frozenset[str]) -> None:
        precheck_requeue(
            ticket_id,
            resolved,
            stage_override,
            allow_regress=regress,
            from_cancelled=from_cancelled,
            from_failed=from_failed,
            from_completed=from_completed,
            native_daemon=daemon,
            ignore_session_ids=will_close,
            idempotent_pending=True,
            infer_regress=True,
            repin_adopted_head=repin_adopted_head,
            adopt_recheck=recheck,
            operator_release=operator_release,
        )

    try:
        closed = close_routed_result_sessions_for_ticket(
            ticket_id,
            resolved,
            command="requeue",
            config=config,
            after_transition=False,
            native_daemon=daemon,
            precheck=_precheck,
        )
        result = requeue_ticket(
            ticket_id,
            resolved,
            stage_override,
            allow_regress=regress,
            from_cancelled=from_cancelled,
            from_failed=from_failed,
            from_completed=from_completed,
            native_daemon=daemon,
            ignore_session_ids=frozenset(closed),
            # bounded=True (#2501): operator command. settle_lagging_row
            # (#2692) may first route this row's recorded sentinel under its
            # OWN bounded lock (the routing the dispatch loop would apply); the
            # lock-free pre-checks and a confirmed routed-orphan close (#2517)
            # also precede the dev-queue lock. A timeout there leaves the row
            # parked and the session closed, the state a normal park leaves.
            bounded=True,
            idempotent_pending=True,
            infer_regress=True,
            reset_attempts=reset_attempts,
            repin_adopted_head=repin_adopted_head,
            adopt_recheck=recheck,
            review_feedback=review_feedback,
            operator_release=operator_release,
        )
    except RequeueLiveSessionError as exc:
        _reason_tag, message = classify_requeue_live_session_error(exc)
        raise click.ClickException(message) from exc
    if result["already_pending"]:
        echo_pending_noop(
            ticket_id,
            resolved,
            str(result["to_stage"]),
            daemon,
            reset_attempts_ignored=reset_attempts,
        )
        return
    echo_requeue_outcome(ticket_id, resolved, result)


@dev_queue.command(name="drain")
@click.option(
    "--held",
    "held_flag",
    is_flag=True,
    required=True,
    help=(
        "Required. Drains every Rule-5 availability-park ticket"
        " (disposition=awaiting_operator) back to PENDING at its own"
        " current stage. Does NOT release A3 force-holds"
        " (proactive stop-before-finalize) -- those release only via"
        " `cw dev-queue approve <ticket>`, since their gate checks caller"
        " provenance. Morning routine is two commands: this one for"
        " availability parks, `approve` per deliberate force-hold."
    ),
)
@click.option("--client", "-c", "client", required=True, help="Client name.")
@click.option("--lane", "lane_name", default=None, help="Restrict to a single lane.")
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    default=False,
    help="List what would be drained without mutating anything.",
)
@handle_errors
def dev_queue_drain(
    held_flag: bool, client: str, lane_name: str | None, dry_run: bool
) -> None:
    """Resume every held (Rule-5 availability-park) ticket for CLIENT.

    Re-fires each selected ticket through requeue_ticket at its own current
    stage (RFC 0011 A4). A3 force-holds are out of scope -- release those with
    `cw dev-queue approve <ticket>` instead. See docs/dispatch-runbook.md.
    """
    del held_flag  # required flag; no other mode exists yet (R6)
    outcomes = drain_held_tickets(client, lane=lane_name, dry_run=dry_run)
    if not outcomes:
        suffix = f" (lane={lane_name})" if lane_name else ""
        click.echo(f"No held tickets to drain for {client}{suffix}.")
        return
    failed = 0
    for outcome in outcomes:
        if outcome["status"] == "requeued":
            record_event(
                OrchestratorEventType.TICKET_REQUEUED,
                {
                    "ticket_id": outcome["ticket_id"],
                    "client": client,
                    "from_stage": outcome["from_stage"],
                    "to_stage": outcome["to_stage"],
                    "reason": "cli_drain_held",
                    "regressed": False,
                },
            )
            click.echo(
                f"Drained {outcome['ticket_id']} ({client}): {outcome['detail']}"
            )
        elif outcome["status"] == "would_requeue":
            click.echo(
                f"[dry-run] Would drain {outcome['ticket_id']} ({client})"
                f" at {outcome['detail']}."
            )
        else:
            failed += 1
            click.echo(
                f"Failed to drain {outcome['ticket_id']} ({client}):"
                f" {outcome['detail']}",
                err=True,
            )
    if failed:
        msg = (
            f"{failed} of {len(outcomes)} held ticket(s) failed to drain for {client}."
        )
        raise click.ClickException(msg)


@dev_queue.command(name="unblock")
@click.argument("ticket_id")
@click.option("--client", "-c", default=None, help="Client name.")
@handle_errors
def dev_queue_unblock(ticket_id: str, client: str | None) -> None:
    """Clear salvage-park markers and requeue a ticket parked by salvage.

    The ticket must be BLOCKED_ON_USER and its session's reap_reason must be
    SALVAGE_PARKED (a session field, not a task status).
    Clears both last_result and reap_reason on the session, then
    sets the task back to PENDING.
    """
    config = load_orchestrator_config()
    resolved = resolve_client(ticket_id, config, client)
    unblock_ticket(ticket_id, resolved)
    record_event(
        OrchestratorEventType.TICKET_UNBLOCKED,
        {"ticket_id": ticket_id, "client": resolved},
    )
    click.echo(f"Unblocked {ticket_id} ({resolved}): cleared park markers, PENDING")


def _warn_removed_state(ticket: str, client: str, removed: list[TicketTask]) -> None:
    """Name, on stderr, what a removal discarded from rows holding constraints (#4051).

    Printed after the rows are gone, from the rows ``remove_ticket`` deleted;
    never blocks. A row without operator constraints prints nothing.
    """
    for row in removed:
        if row.operator_constraints:
            click.echo(
                f"warning: removal of {ticket} ({client}) discarded"
                f" {removal_loss_summary(row)}. Operator constraints cannot be"
                " re-entered as recorded (each carries an actor, round and kind).",
                err=True,
            )


@dev_queue.command(name="remove")
@click.argument("tickets", nargs=-1, required=True)
@click.option("--client", "-c", "client", required=True, help="Client name")
@click.option(
    "--all",
    "-a",
    "remove_all",
    is_flag=True,
    default=False,
    help="Remove all matching entries when multiple match",
)
@click.option(
    "--status",
    "-s",
    "status_filter",
    type=click.Choice([e.value for e in QueueItemStatus]),
    default=None,
    help=(
        "Narrow to rows at this status before matching -- lets a filtered"
        " single match remove without --all (GitHub #2100)."
    ),
)
@click.option(
    "--disposition",
    "disposition_filter",
    default=None,
    help=(
        "Narrow to rows with this disposition before matching (e.g."
        " terminal_sibling) -- combines with --status; lets a filtered"
        " single match remove without --all (GitHub #2100)."
    ),
)
@handle_errors
def dev_queue_remove(
    tickets: tuple[str, ...],
    client: str,
    remove_all: bool,
    status_filter: str | None,
    disposition_filter: str | None,
) -> None:
    """Remove dev-queue task(s) for the given ticket(s) and client."""
    status_enum = QueueItemStatus(status_filter) if status_filter else None
    for index, ticket in enumerate(tickets):
        try:
            # bounded=True (#2501): operator command; nothing precedes the lock.
            removed = remove_ticket(
                ticket,
                client,
                remove_all=remove_all,
                status=status_enum,
                disposition=disposition_filter,
                bounded=True,
            )
        except LockTimeoutError:
            _report_partial_progress(
                list(tickets[:index]),
                list(tickets[index:]),
                done_label="Removed",
                remaining_label="Not removed (lock timed out)",
                retry_note=(
                    "`remove` is not idempotent: re-run it for the not-removed"
                    " tickets only, with the same options; repeating a removed"
                    " ticket fails with 'No dev-queue task found'."
                ),
            )
            raise
        click.echo(f"Removed {ticket} from {client} dev-queue.")
        _warn_removed_state(ticket, client, removed)


@dev_queue.command(name="cancel")
@click.argument("tickets", nargs=-1, required=True)
@click.option("--client", "-c", "client", required=True, help="Client name")
@handle_errors
def dev_queue_cancel(tickets: tuple[str, ...], client: str) -> None:
    """Cancel dev-queue task(s) and stop any running session."""
    state = load_state()
    daemon = get_native_daemon_client()
    sources = ViewSources()
    for index, ticket in enumerate(tickets):
        try:
            # bounded=True (#2501): operator command; only read-only state and
            # daemon-client setup precede the lock, and each earlier ticket is
            # fully committed (queue write + daemon.stop) before the next one.
            cleared_session_ids = cancel_ticket(ticket, client, bounded=True)
        except LockTimeoutError:
            _report_partial_progress(
                list(tickets[:index]),
                list(tickets[index:]),
                done_label="Cancelled",
                remaining_label="Not cancelled (lock timed out)",
                retry_note=(
                    "`cancel` is idempotent: re-running the full command is safe."
                ),
            )
            raise
        for old_session_id in cleared_session_ids:
            if old_session_id is not None:
                sess = state.find_by_name_or_id(old_session_id)
                if sess is not None and sess.surface_ref is not None:
                    daemon.stop(sess.surface_ref)
        click.echo(f"Cancelled {ticket} in {client} dev-queue.")
        echo_resulting_row(ticket, client, sources=sources)
