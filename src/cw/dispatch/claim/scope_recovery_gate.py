"""Pre-spawn gate for rows in plan scope drift recovery (#4042).

``preflight_before_spawn``'s first step, so a row that must not spawn is stopped
before any worktree is provisioned. In order:

1. A pending replan archive is finished; a row whose archive cannot be finished
   parks ``scope_archive_incomplete``.
2. A returned plan awaiting signature may be planned only on a lane that can
   produce a reviewed plan.
3. An open retry runs only on an IMPL backend that checks the retry boundary,
   and only while everything it rests on still reads the same: a differing value
   invalidates it, an unreadable one defers the claim with nothing charged.

The stages and backends are resolved from the same client object that would
build the executor. No outcome here is a spawn error, so the lane loop goes on.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import TYPE_CHECKING

from cw.dev_queue import dev_queue_lock, load_dev_queue, save_dev_queue
from cw.dev_queue.next_commands import dev_queue_command
from cw.dev_queue.plan_signing import plan_return_refusal
from cw.dev_queue.scope_recovery_state import finish_scope_archive
from cw.dev_queue.scope_retry_check import check_open_retry
from cw.dispatch.claim.events import _emit_scope_retry_unverified_skip_event
from cw.dispatch.claim.outcome import _SpawnOutcome, park_before_spawn
from cw.dispatch.scope_retry import (
    SCOPE_RETRY_DEFER,
    defer_unverified_retry,
    invalidate_open_scope_retry,
)
from cw.executor import resolve_executor_config, resolve_pipeline_stages
from cw.models import Stage
from cw.models.scope_recovery import (
    RETRY_IMPL_BACKENDS,
    SCOPE_ARCHIVE_INCOMPLETE_DISPOSITION,
    awaits_plan_signature,
    clear_unverified_streak,
    impl_retry,
    open_retry,
)
from cw.pr_hydrate import _resolve_repo_slug
from cw.queue_rows import _find_running_row, _revert_claimed_task_to_pending
from cw.review_engine.constants import CAUSE_BACKEND_UNSUPPORTED
from cw.stage_verification.impl_gates import measure_installed_scope
from cw.worktree import _git_dir

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cw.models import ClientConfig, TicketTask
    from cw.models.scope_recovery import ScopeRecoveryReceipt

_log = logging.getLogger("cw.dispatch")

_CLAIM_LOST = "claim_lost"


@contextmanager
def _claimed_row(task: TicketTask, client: ClientConfig) -> Iterator[TicketTask | None]:
    """The stored RUNNING row of this claim, saved on exit; None once it is gone."""
    with dev_queue_lock():
        store = load_dev_queue()
        row = _find_running_row(
            store, task.ticket_id, client.name, created_at=task.created_at
        )
        yield row
        if row is not None:
            save_dev_queue(store)


def _finish_pending_archive(
    task: TicketTask, client: ClientConfig
) -> _SpawnOutcome | None:
    """Finish every pending replan archive before the row may spawn."""
    if not any(
        r.action == "replan" and r.state == "pending" for r in task.scope_recoveries
    ):
        return None
    with _claimed_row(task, client) as row:
        if row is None:
            return _SpawnOutcome(occupied=True, error=_CLAIM_LOST)
        outcomes = [
            finish_scope_archive(row, receipt)
            for receipt in row.scope_recoveries
            if receipt.action == "replan" and receipt.state == "pending"
        ]
        task.scope_recoveries = row.scope_recoveries
    left = next((outcome for outcome in outcomes if not outcome.complete), None)
    if left is None:
        return None
    return park_before_spawn(
        task,
        client,
        disposition=SCOPE_ARCHIVE_INCOMPLETE_DISPOSITION,
        breadcrumbs=(
            f"archive incomplete ({', '.join(left.names)}: {left.cause}); resolve"
            " it, then re-run the recovery command"
        ),
        count_streak=False,
    )


def _park_lane(
    task: TicketTask, client: ClientConfig, refusal: str, backend: str
) -> _SpawnOutcome:
    """Park a row whose lane cannot run the stage its recovery needs."""
    _log.warning(
        "dispatch: scope recovery gate parked %s/%s — %s (backend %s)",
        client.name,
        task.ticket_id,
        refusal,
        backend,
    )
    requeue = dev_queue_command("requeue", task)
    return park_before_spawn(
        task,
        client,
        disposition=refusal,
        breadcrumbs=(
            f"{task.stage.value} cannot run on this lane ({backend}); restore the"
            f" stage on claude-native or codex, then {requeue}"
        ),
        count_streak=False,
    )


def _hold_unreviewable_plan(
    task: TicketTask, client: ClientConfig
) -> _SpawnOutcome | None:
    backend = resolve_executor_config(task.stage, task, client).backend
    refusal = plan_return_refusal(resolve_pipeline_stages(task, client), backend)
    if refusal is None:
        return None
    return _park_lane(task, client, refusal, backend)


def _invalidate_claim(
    task: TicketTask, client: ClientConfig, reason: str
) -> _SpawnOutcome:
    with _claimed_row(task, client) as row:
        if row is not None:
            invalidate_open_scope_retry(row, reason)
    return _SpawnOutcome(capability_parked=True, error=reason)


def _defer_claim(task: TicketTask, client: ClientConfig, reason: str) -> _SpawnOutcome:
    """Release the claim of an unverifiable retry: nothing charged or spawned.

    The row is left claimable: the session-end re-pin reads origin too, and a
    row waiting on it would never be rechecked, so never paged. This gate
    rereads the head before any later spawn.
    """
    with _claimed_row(task, client) as row:
        if row is not None:
            defer_unverified_retry(row, reason, boundary="dispatch")
    _revert_claimed_task_to_pending(
        client.name,
        task.ticket_id,
        defer_for=SCOPE_RETRY_DEFER,
        created_at=task.created_at,
        settle_adopted_pin=False,
    )
    _log.warning(
        "scope_retry_deferred: ticket=%s client=%s reason=%s",
        task.ticket_id,
        client.name,
        reason,
    )
    _emit_scope_retry_unverified_skip_event(client.name, task.ticket_id)
    return _SpawnOutcome(occupied=True, error=reason)


def _end_dispatch_streak(
    task: TicketTask, client: ClientConfig, receipt: ScopeRecoveryReceipt
) -> None:
    """A full successful check ends a dispatch streak, never a worker one."""
    if receipt.unverified_boundary != "dispatch":
        return
    with _claimed_row(task, client) as row:
        stored = None if row is None else open_retry(row)
        if stored is not None:
            clear_unverified_streak(stored)
    clear_unverified_streak(receipt)


def _hold_unready_retry(
    task: TicketTask, client: ClientConfig, receipt: ScopeRecoveryReceipt
) -> _SpawnOutcome | None:
    backend = resolve_executor_config(Stage.IMPL, task, client).backend
    if backend not in RETRY_IMPL_BACKENDS:
        return _park_lane(task, client, CAUSE_BACKEND_UNSUPPORTED, backend)
    check = check_open_retry(
        task,
        client,
        receipt,
        load_dev_queue().tasks,
        repo=_resolve_repo_slug(_git_dir(client)),
        meter=measure_installed_scope,
    )
    if check.diverged is not None:
        return _invalidate_claim(task, client, check.diverged)
    if check.unreadable is not None:
        return _defer_claim(task, client, check.unreadable)
    _end_dispatch_streak(task, client, receipt)
    return None


def hold_unready_scope_recovery(
    task: TicketTask, client: ClientConfig
) -> _SpawnOutcome | None:
    """Stop claimed *task* when its recovery state forbids this spawn.

    Returns None for every row that may spawn.
    """
    outcome = _finish_pending_archive(task, client)
    if outcome is not None:
        return outcome
    if awaits_plan_signature(task) and task.stage == Stage.PLAN:
        return _hold_unreviewable_plan(task, client)
    receipt = impl_retry(task)
    return None if receipt is None else _hold_unready_retry(task, client, receipt)
