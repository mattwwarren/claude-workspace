"""BLOCKED_ON_USER wedge detectors and remedies for ``cw doctor`` (classes 5, 7, 13).

The dead-session BLOCKED_ON_USER detector (class-5), the #2100
terminal_sibling duplicate-park detector (class-7) and the advisory-only
operator-gated-park detector (class-13, #2739), their shared predicates, and
the two queue mutators the reap applies for classes 5 and 7:
:func:`_collapse_blocked_on_user_tasks` (also reached from
``loop_health._reap_session_by_selector`` through a deferred import of the
package) and :func:`_cancel_terminal_sibling_parks`. The only submodule that
logs; ``_log`` is bound to the pinned :data:`_LOGGER_NAME`. Imports
``_constants``. Split out of the flat ``doctor/wedge.py`` (#2164).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.config import state_file
from cw.dev_queue import transition_task_status
from cw.dev_queue.next_commands import (
    HUMAN_GATE_LABEL,
    HUMAN_GATE_PURPOSE_LABEL,
    is_human_gate_command,
    next_commands,
)
from cw.doctor._shared import WedgeFinding
from cw.doctor.wedge._constants import (
    _CODEX_FIX_BLOCKED_REASON_PREFIX,
    _DIRTY_WORKTREE_DISPOSITION,
    _HUMAN_GATED_PARK_DISPOSITIONS,
    _LOGGER_NAME,
    _OPERATOR_GATED_PARK_DISPOSITIONS,
    _TOOL_DENIED_BLOCKER_REASON,
    _WEDGE_BLOCKED_DEAD_SESSION,
    _WEDGE_OPERATOR_GATED_PARK,
    _WEDGE_TERMINAL_SIBLING,
)
from cw.models import QueueItemStatus, ReapReason, Stage, occupies_lane_slot
from cw.models.session import session_statuses_by_id
from cw.native_daemon import get_native_daemon_client
from cw.reconcile._shared import resolve_session_for_task
from cw.stage_preflight import canonical_reason
from cw.ticket_view import ViewSources, next_command_facts

if TYPE_CHECKING:
    from cw.models import CwState, DevQueueStore, Session, TicketTask

_log = logging.getLogger(_LOGGER_NAME)


def _is_dead_session_task(
    task: TicketTask,
    session_by_id: dict[str, Session],
    live_short_ids: set[str],
) -> bool:
    """Return True when a BLOCKED_ON_USER task's session is dead.

    Dead = session_id is None (dirty-worktree / gh-blocked phantom paths),
    OR session not in state, OR surface_ref is None or absent from the live
    daemon roster. Covers all three BLOCKED_ON_USER creation paths (see #590).
    """
    if task.session_id is None:
        return True
    session = session_by_id.get(task.session_id)
    if session is None:
        return True
    if session.surface_ref is None:
        return True
    return session.surface_ref not in live_short_ids


def _is_terminal_sibling_disposition(task: TicketTask) -> bool:
    """True iff *task* carries the terminal_sibling park disposition (#2100).

    The BROAD exclusion — disposition alone, regardless of ``attempts`` or
    ``session_id`` — used by both
    :func:`_check_wedge_dead_session_blocked_on_user` and
    :func:`_collapse_blocked_on_user_tasks` to keep either from ever
    reverting a terminal_sibling row to PENDING: ``park_terminal_sibling_tasks``
    re-parks purely on disposition (a terminal sibling existing for the same
    (client, ticket_id)), not on ``attempts``, so ANY terminal_sibling row
    reverted to PENDING gets re-parked on the very next reconcile pass
    regardless of its claim history. Contrast :func:`_is_terminal_sibling_park`
    below — the NARROWER shape (``session_id is None`` + ``attempts == 0``)
    that is additionally safe to auto-CANCEL under ``--reap``.
    """
    return task.disposition == ReapReason.TERMINAL_SIBLING.value


def _is_operator_gated_park(task: TicketTask) -> bool:
    """True iff *task* is parked on a deliberate operator gate (#2730).

    Disposition in ``_OPERATOR_GATED_PARK_DISPOSITIONS`` (finalize_gate_held,
    stale_dispatch_gate, attempt_cap_blocked, and the RFC 0016 adoption parks
    adopted_head_drift, adopt_pr_state_unknown, the legacy adopt_pr_not_green,
    the claim-time review_approval_gate, the claim-time review_capability_unmet
    (#3790), the pre-spawn worktree_setup_failed (#4445), and the pre-dispatch
    tracker_mcp_gate),
    OR a
    ``blocked_reason`` carrying the codex fix-loop prefix (those rows have
    disposition ``blocked``). Such a row always looks dead, but a reap revert
    re-derives the same park or re-dispatches a ticket that already has a PR.
    Shared by the class-5 detector, the collapse and the class-13 advisory
    (:func:`_check_wedge_operator_gated_park`) so the three can never
    disagree.
    """
    if (
        task.disposition is not None
        and canonical_reason(task.disposition) in _OPERATOR_GATED_PARK_DISPOSITIONS
    ):
        return True
    return bool(
        task.blocked_reason
        and task.blocked_reason.startswith(_CODEX_FIX_BLOCKED_REASON_PREFIX)
    )


def _is_tool_denied_park(task: TicketTask) -> bool:
    """True iff *task* was parked by a classifier tool denial (#2617)."""
    return task.blocked_reason == _TOOL_DENIED_BLOCKER_REASON


def _record_decision_step(task: TicketTask) -> str:
    """The operator's next step after reading the denial, by *task* stage.

    ``cw dev-queue resolve`` accepts only a plan-stage park and requeues the row
    itself. ``cw review constrain`` text is read by IMPL and REVIEW. No row
    command records a decision any other stage reads.
    """
    target = f"{task.ticket_id} -c {task.client}"
    requeue = f"cw dev-queue requeue {target}"
    constrain = f"cw review constrain {target} --file <decisions.md>"
    if task.stage == Stage.PLAN:
        return (
            f"record the decision with cw dev-queue resolve {target}"
            " --file <decisions.md>"
        )
    if task.stage in (Stage.IMPL, Stage.REVIEW):
        return f"record the decision with {constrain} followed by {requeue}"
    return (
        "correct the cause of the denial (the text the denial cites) and run "
        f"{requeue}; no row command records a decision the {task.stage.value} "
        f"stage reads. When the remedy is a code change, use {constrain} "
        f"followed by {requeue} --stage impl --regress"
    )


def _tool_denied_recipe(task: TicketTask) -> str:
    """Recipe for a ``tool_denied`` dead-session row (#2617).

    Points at the Comment provenance rule rather than the reap hint. The row
    stores only the latest ``blocked_reason`` and an ``attempts`` counter, so
    the recipe cannot say the last N attempts hit the same denial; it names the
    count it has and hedges the cause.
    """
    return (
        "BLOCKED_ON_USER task parked tool_denied (the auto-mode classifier denied "
        f"a tool call; {task.attempts} attempt(s) so far) with a dead session may hold "
        "a lane slot. Do not revert it blind: when the denial cites instruction "
        "poisoning, a re-dispatch hits the same denial. Check the ticket's comments "
        "for an unmarked one that says it was authored or relayed by an orchestrator "
        "session: the Comment provenance rule in docs/headless-contract.md section 14 "
        "treats it as agent analysis, so the worker rightly refused to act on it. "
        "Read the denial in the parked session's blocker (cw session result <ref>), "
        f"then {_record_decision_step(task)}. "
        "A denial unrelated to provenance clears with "
        f"cw dev-queue requeue {task.ticket_id} -c {task.client}."
    )


def _dead_session_recipe(task: TicketTask) -> str:
    """Recipe for a dead-session class-5 finding (#2617).

    Every row except a ``tool_denied`` park gets the generic reap hint. It says
    "may hold" (#3774): a dead-by-roster row whose session record is already
    terminal, or that names none, is a settled park and holds no lane slot;
    one whose record is still ACTIVE (the crash path) does.
    """
    if _is_tool_denied_park(task):
        return _tool_denied_recipe(task)
    return (
        "BLOCKED_ON_USER task with dead session may hold a lane slot. "
        "Run: cw doctor --reap to revert task to PENDING."
    )


def _check_wedge_dead_session_blocked_on_user(
    state: CwState,
    queue: DevQueueStore,
) -> list[WedgeFinding]:
    """Detect BLOCKED_ON_USER tasks whose sessions are dead (OOM/crash path).

    Guards daemon I/O: list_live_session_short_ids() is only called when at
    least one BLOCKED_ON_USER task exists in the queue.

    Human-gated parks (disposition in _HUMAN_GATED_PARK_DISPOSITIONS) are
    excluded outright (#1653): their worker exited by design, so they always
    look "dead" to this heuristic, but they are waiting on an operator, not
    wedged — reverting them re-runs the identical park.

    Operator-gated parks (#2730: finalize_gate_held, stale_dispatch_gate,
    attempt_cap_blocked, and codex_fix_* blocked reasons) are excluded the same
    way, via _is_operator_gated_park: reverting one re-derives the park or
    re-dispatches a ticket that already has a PR.

    A terminal_sibling park (#2100) is likewise excluded outright: it too
    always has session_id is None (park_terminal_sibling_tasks clears it) and
    so always looks "dead" to this heuristic, but reverting ANY terminal_sibling
    row to PENDING just gets it re-parked terminal_sibling on the next
    reconcile pass (see _is_terminal_sibling_disposition) — its remedy is
    CANCEL, and only for the narrower reap-eligible shape (see
    _WEDGE_TERMINAL_SIBLING/_check_wedge_terminal_sibling_park).

    A ``tool_denied`` row (#2617) keeps its class and reap selection; only its
    recipe changes to a provenance pointer (:func:`_tool_denied_recipe`).
    """
    candidates = [
        t
        for t in queue.tasks
        if t.status == QueueItemStatus.BLOCKED_ON_USER
        and t.disposition not in _HUMAN_GATED_PARK_DISPOSITIONS
        and t.disposition != _DIRTY_WORKTREE_DISPOSITION
        and not _is_terminal_sibling_disposition(t)
        and not _is_operator_gated_park(t)
    ]
    if not candidates:
        return []

    session_by_id = {s.id: s for s in state.sessions}
    live_short_ids = get_native_daemon_client().list_live_session_short_ids()

    findings: list[WedgeFinding] = []
    for task in candidates:
        if not _is_dead_session_task(task, session_by_id, live_short_ids):
            continue
        findings.append(
            WedgeFinding(
                wedge_class=_WEDGE_BLOCKED_DEAD_SESSION,
                session_id=task.session_id,
                ticket_id=task.ticket_id,
                recipe=_dead_session_recipe(task),
                state_file=str(state_file()),
                client=task.client,
            )
        )
    return findings


def _is_terminal_sibling_park(task: TicketTask) -> bool:
    """True iff *task* is a #2100 terminal_sibling duplicate park.

    BLOCKED_ON_USER + disposition == ReapReason.TERMINAL_SIBLING +
    session_id is None + attempts == 0 — exactly the shape
    ``park_terminal_sibling_tasks`` (``cw.reconcile.tasks``) stamps: a row
    ``add_ticket`` minted during a lock-contention race, never claimed
    (attempts == 0, ``ever_spawned=False`` at construction — see
    ``cw.reconcile.review_recipes.auto_fix_ci``), for a ticket whose real row
    already reached COMPLETED or CANCELLED. The ``attempts == 0`` guard
    matters: a row with claim history is not this narrow duplicate shape and
    is left to the existing dead-session wedge class
    (``_check_wedge_dead_session_blocked_on_user``) instead. Shared by the
    class-7 detector and its ``--reap`` remedy so the two can never select a
    different row set.
    """
    return (
        task.status == QueueItemStatus.BLOCKED_ON_USER
        and task.disposition == ReapReason.TERMINAL_SIBLING.value
        and task.session_id is None
        and task.attempts == 0
    )


def _check_wedge_terminal_sibling_park(queue: DevQueueStore) -> list[WedgeFinding]:
    """Detect #2100 terminal_sibling duplicate parks holding a lane slot.

    Distinct from class-5 (``_check_wedge_dead_session_blocked_on_user``,
    which excludes this disposition outright): that class's remedy is to
    revert the row to PENDING, but a terminal_sibling park has nothing to
    revert TO — the ticket's real row already finished — so reverting it
    just gets it re-parked terminal_sibling on the very next reconcile pass
    (a silent ping-pong; see ``_cancel_terminal_sibling_parks`` for the
    correct CANCEL remedy). Needs no daemon/session lookup, unlike class-5:
    ``_is_terminal_sibling_park`` is a pure predicate over the row itself.
    """
    return [
        WedgeFinding(
            wedge_class=_WEDGE_TERMINAL_SIBLING,
            session_id=None,
            ticket_id=task.ticket_id,
            recipe=(
                "BLOCKED_ON_USER task parked terminal_sibling holds a lane"
                " slot for a ticket whose real row already finished. Run:"
                " cw doctor --reap to cancel this duplicate row."
            ),
            state_file=str(state_file()),
            client=task.client,
        )
        for task in queue.tasks
        if _is_terminal_sibling_park(task)
    ]


def _operator_gated_park_recipe(
    task: TicketTask, session: Session | None, sources: ViewSources
) -> str:
    """The class-13 recipe: why the row is left alone and its own next command.

    The command and purpose are the first ``next_commands`` entry, resolved as
    the ``cw dev-queue tasks`` NEXT cell resolves it (``next_command_facts``).
    Recipe lines are read by orchestrator and agent sessions, so a human-kept
    gate's command is rendered under the operator-only label instead of as a
    bare runnable step. Never names ``cw doctor --reap``: the reap does not
    act on this class.
    """
    facts = next_command_facts(task, sources)
    first = next_commands(
        task,
        session=session,
        operator_opt_in=facts.operator_opt_in,
        pipeline_position=facts.position,
        finalize_in_pipeline=facts.finalize_in_pipeline,
    )[0]
    parked = " / ".join(
        part for part in (task.disposition, task.blocked_reason) if part
    )
    purpose = first.purpose.removeprefix(HUMAN_GATE_PURPOSE_LABEL)
    if is_human_gate_command(task, first):
        step = (
            f"Next, for the human operator only ({HUMAN_GATE_LABEL}): "
            f"{first.command} ({purpose})."
        )
    else:
        step = f"Next: {first.command} ({purpose})."
    return (
        f"BLOCKED_ON_USER task parked {parked} holds a lane slot "
        f"(lane {task.lane}); it is waiting on an operator, not wedged, and "
        f"doctor leaves it untouched. {step}"
    )


def _check_wedge_operator_gated_park(
    state: CwState,
    queue: DevQueueStore,
) -> list[WedgeFinding]:
    """Advise on operator-gated BLOCKED_ON_USER parks that hold a lane slot (#2739).

    Class 13, advisory only. The visible counterpart of the class-5 exclusion:
    class 5 skips an operator-gated park because it only looks dead, so
    without this class a lane slot held by such a row is named by no finding.
    Reports a row iff it is BLOCKED_ON_USER (class 5's candidate status),
    ``occupies_lane_slot`` with the state's session statuses (the authority
    dispatch, the board and ``lane_stats`` count with; it drops a
    terminal_sibling park, class 7's, and a settled park whose worker is
    finished and whose claim is settled, #3774) and ``_is_operator_gated_park``
    (class 5's own exclusion predicate, so
    "class 5 skipped it because of the gate" and "this class reports it" are
    the same row set, minus settled parks). No daemon lookup: liveness here is
    the state file's session status only, as dispatch reads it, and no
    lane-cap comparison (that would need ``clients.yaml``).

    Read-only and unaudited: nothing here mutates, logs or records an event,
    and ``_reap_wedge_findings`` feeds this class to no selector. Returns
    before touching config when no row qualifies.
    """
    session_statuses = session_statuses_by_id(state.sessions)
    candidates = [
        t
        for t in queue.tasks
        if t.status == QueueItemStatus.BLOCKED_ON_USER
        and occupies_lane_slot(t, session_statuses=session_statuses)
        and _is_operator_gated_park(t)
    ]
    if not candidates:
        return []
    sources = ViewSources()
    return [
        WedgeFinding(
            wedge_class=_WEDGE_OPERATOR_GATED_PARK,
            session_id=task.session_id,
            ticket_id=task.ticket_id,
            recipe=_operator_gated_park_recipe(
                task, resolve_session_for_task(task, state), sources
            ),
            state_file=str(state_file()),
            client=task.client,
        )
        for task in candidates
    ]


def _collapse_blocked_on_user_tasks(
    queue: DevQueueStore,
    keys: set[tuple[str, str]],
) -> bool:
    """Revert oldest BLOCKED_ON_USER task to PENDING; cancel duplicates.

    For each ``(client, ticket_id)`` in *keys*, sorts that client's
    BLOCKED_ON_USER tasks for the ticket by created_at (ascending), reverts the
    first (oldest) to PENDING with session_id cleared, and cancels the rest.
    Skips the whole group (no mutation) when the oldest task already has
    ``pr_url`` set — see the inline comment at the guard for why.

    Matching is client-precise (#2928): a ticket number repeats across clients,
    so another client's row that shares the ticket id is never a duplicate here.

    Human-gated parks are never touched (#1653): rows whose disposition is in
    _HUMAN_GATED_PARK_DISPOSITIONS are filtered out before any mutation, as
    defense in depth behind the class-5 detector's own exclusion — this
    helper is also reached from loop_health._reap_session_by_selector, whose
    callers select tickets by other criteria.

    Operator-gated parks (#2730, see _is_operator_gated_park) are filtered out
    the same way.

    A terminal_sibling park (#2100) is excluded the same way, for the same
    defense-in-depth reason — reverting one to PENDING here would just get it
    re-parked terminal_sibling on the next reconcile pass, the exact
    ping-pong #2100 reports; its correct --reap remedy is
    ``_cancel_terminal_sibling_parks`` instead. This is what stops the
    ping-pong even for a caller (loop_health._reap_session_by_selector) that
    never routes through the class-7 detector at all.

    Returns True when any mutation was applied.
    """
    changed = False
    for client, ticket_id in sorted(keys):
        all_blocked = [
            t
            for t in queue.tasks
            if t.client == client
            and t.ticket_id == ticket_id
            and t.status == QueueItemStatus.BLOCKED_ON_USER
        ]
        tasks_for_ticket = [
            t
            for t in all_blocked
            if t.disposition not in _HUMAN_GATED_PARK_DISPOSITIONS
            and t.disposition != _DIRTY_WORKTREE_DISPOSITION
            and not _is_terminal_sibling_disposition(t)
            and not _is_operator_gated_park(t)
        ]
        if len(tasks_for_ticket) < len(all_blocked):
            _log.warning(
                "Ticket %s: %d BLOCKED_ON_USER row(s) parked on a human or "
                "operator gate (#2730) or terminal_sibling (#2100) left "
                "untouched by collapse; "
                "release via requeue/approve/a gate recipe, or "
                "cw doctor --reap for a terminal_sibling row.",
                ticket_id,
                len(all_blocked) - len(tasks_for_ticket),
            )
        if not tasks_for_ticket:
            continue
        # Stable sort preserves insertion order for equal created_at values.
        tasks_for_ticket.sort(key=lambda t: t.created_at)
        oldest = tasks_for_ticket[0]
        # Why: reverting a task that already has a pr_url clears it and
        # re-enables dispatch, which re-runs FINALIZE against a branch that
        # may already be merged — producing a duplicate/empty PR (#912).
        if oldest.pr_url:
            _log.warning(
                "Skipping _collapse_blocked_on_user_tasks for ticket %s: "
                "oldest BLOCKED_ON_USER task has pr_url set (%s). "
                "Will not revert to PENDING.",
                ticket_id,
                oldest.pr_url,
            )
            continue
        transition_task_status(oldest, QueueItemStatus.PENDING)
        oldest.session_id = None
        changed = True
        for dup in tasks_for_ticket[1:]:
            transition_task_status(dup, QueueItemStatus.CANCELLED)
            changed = True
    return changed


def _cancel_terminal_sibling_parks(
    queue: DevQueueStore, keys: set[tuple[str, str]]
) -> bool:
    """CANCEL every BLOCKED_ON_USER terminal_sibling park for *keys* (#2100).

    Deliberately NOT a reuse of ``_collapse_blocked_on_user_tasks``: that
    helper reverts the OLDEST blocked row of a ticket to PENDING because
    there IS a legitimate park to recover — a terminal_sibling park has
    nothing to recover, since the ticket's real row already reached
    COMPLETED/CANCELLED, so reverting it to PENDING would just get it
    re-parked terminal_sibling on the very next reconcile pass (the exact
    ping-pong #2100 reports). Every matching row is CANCELLED outright
    instead. Matches via ``_is_terminal_sibling_park`` — the same predicate
    the class-7 detector uses — so this can never touch a ticket's real,
    non-duplicate row, even when *keys* also names one.

    *keys* are ``(client, ticket_id)`` pairs (#2928): matching is client-precise,
    so another client's sibling park that shares a ticket number is left alone.
    """
    changed = False
    for task in queue.tasks:
        if (task.client, task.ticket_id) in keys and _is_terminal_sibling_park(task):
            transition_task_status(task, QueueItemStatus.CANCELLED)
            changed = True
    return changed
