"""The claim path's use of cw's plan copy (RFC 0028 H3, #4600).

An IMPL claim whose worktree lost ``.cw/plan.md`` gets it back before any worker
starts, whatever the harness, or parks ``plan_missing``. A claim whose
approved-plan bypass could not write the copy parks at PLAN. Neither spawned
anything, so neither is charged or counted by the lane breaker.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.dev_queue.dispositions import PLAN_COPY_WRITE_FAILED_DISPOSITION
from cw.dev_queue.next_commands import dev_queue_command
from cw.dispatch.claim.outcome import park_before_spawn
from cw.dispatch.plan_copy_gate import write_failed_breadcrumbs, write_failed_reason
from cw.models import Stage
from cw.plan_copy import PlanCopyWriteError, restore_plan_copy
from cw.stage_verification.impl_block import PLAN_MISSING

if TYPE_CHECKING:
    from pathlib import Path

    from cw.dispatch.claim.outcome import _SpawnOutcome
    from cw.models import ClientConfig, TicketTask
    from cw.plan_copy import PlanCopyRefusedError


def restore_impl_plan(task: TicketTask, worktree_path: Path) -> None:
    """Restore a missing plan for an IMPL claim; every other stage is untouched."""
    if task.stage == Stage.IMPL:
        restore_plan_copy(task, worktree_path)


def park_plan_copy(
    task: TicketTask,
    client: ClientConfig,
    exc: PlanCopyWriteError | PlanCopyRefusedError,
) -> _SpawnOutcome:
    """Park the claimed row for a copy cw could not write or would not trust."""
    if isinstance(exc, PlanCopyWriteError):
        return park_before_spawn(
            task,
            client,
            disposition=PLAN_COPY_WRITE_FAILED_DISPOSITION,
            breadcrumbs=write_failed_breadcrumbs(task, exc),
            blocked_reason=write_failed_reason(exc),
            count_streak=False,
        )
    replan = dev_queue_command("requeue", task, "--stage", "plan", "--regress")
    return park_before_spawn(
        task,
        client,
        disposition=PLAN_MISSING,
        breadcrumbs=f"{exc}; re-run planning: {replan}",
        blocked_reason=f"{PLAN_MISSING}: {exc.check}",
        count_streak=False,
    )
