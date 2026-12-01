"""Pre-spawn gate for rows in plan scope drift recovery (#4042).

``preflight_before_spawn``'s first step, so a held row parks before any worktree
is provisioned. A returned plan awaiting signature may be planned only on a lane
that can produce a reviewed plan: the stages and the backend are resolved from
the same client object that would build the executor.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.dev_queue.next_commands import dev_queue_command
from cw.dev_queue.plan_signing import plan_return_refusal
from cw.dispatch.claim.outcome import park_before_spawn
from cw.executor import resolve_executor_config, resolve_pipeline_stages
from cw.models import Stage
from cw.models.scope_recovery import awaits_plan_signature

if TYPE_CHECKING:
    from cw.dispatch.claim.outcome import _SpawnOutcome
    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger("cw.dispatch")


def hold_unready_scope_recovery(
    task: TicketTask, client: ClientConfig
) -> _SpawnOutcome | None:
    """Park claimed *task* when its recovery state forbids this spawn.

    An unsigned held row at PLAN parks under the ``plan_return_refusal`` code
    when the lane cannot review its returned plan. Returns None for every row
    that may spawn.
    """
    if not awaits_plan_signature(task) or task.stage != Stage.PLAN:
        return None
    backend = resolve_executor_config(task.stage, task, client).backend
    refusal = plan_return_refusal(resolve_pipeline_stages(task, client), backend)
    if refusal is None:
        return None
    _log.warning(
        "dispatch: returned-plan gate parked %s/%s — %s (backend %s)",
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
