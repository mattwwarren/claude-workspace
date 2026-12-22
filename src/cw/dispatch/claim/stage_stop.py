"""Claim-time refusal of an operator stop cw cannot apply (#4420, ADR-0027).

``impl_gate`` and ``review_gate`` hold a ticket at the stage before the one they
name. When the lane's pipeline has no such stage, or starts with it, there is no
boundary to hold at and the ticket would run past the stop. The claim screen
parks the PENDING row instead, before anything is claimed, so nothing is
charged. Fixing the config and ``cw dev-queue requeue`` releases it.

Only the two new keys refuse. ``finalize_gate`` and ``signoff`` on a pipeline
without a review stage keep dispatching; ``cw config stops`` warns about them.

Pure config, no I/O, so it is safe under the dev-queue claim lock.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.dev_queue import (
    STAGE_STOP_UNENFORCEABLE_DISPOSITION,
    save_dev_queue,
    transition_task_status,
)
from cw.dev_queue.next_commands import dev_queue_command
from cw.dispatch.claim.events import _emit_stage_stop_unenforceable_event
from cw.executor import resolve_pipeline_stages
from cw.models import QueueItemStatus
from cw.stage_stops import unenforceable_stops

if TYPE_CHECKING:
    from cw.models import ClientConfig, DevQueueStore, TicketTask

_log = logging.getLogger("cw.dispatch")

_PROBLEM_TEXT = {
    "absent": "not in the pipeline",
    "first": "the first stage of the pipeline",
}


def park_stage_stop_unenforceable(
    task: TicketTask,
    client: ClientConfig,
    client_name: str,
    lane: str,
    store: DevQueueStore,
) -> bool:
    """Park *task* when a stop on its lane names no boundary in the pipeline.

    Returns ``True`` iff the row was parked.
    """
    gaps = unenforceable_stops(client, task.lane, resolve_pipeline_stages(task, client))
    if not gaps:
        return False
    gap = gaps[0]
    reason = (
        f"{gap.key}: manual cannot be enforced on lane '{task.lane}': stage"
        f" '{gap.stage.value}' is {_PROBLEM_TEXT[gap.problem]}. Remove {gap.key}"
        " or change the lane's pipeline stages, then run"
        f" `{dev_queue_command('requeue', task)}`."
    )
    transition_task_status(
        task,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition=STAGE_STOP_UNENFORCEABLE_DISPOSITION,
        blocked_reason=reason,
        # BLOCKED_ON_USER assigns pr_url unconditionally; carry the row's link.
        pr_url=task.pr_url,
        unproductive=False,
    )
    save_dev_queue(store)
    _log.warning(
        "dispatch: unenforceable stage stop, park %s/%s lane=%s key=%s problem=%s",
        client_name,
        task.ticket_id,
        lane,
        gap.key,
        gap.problem,
    )
    _emit_stage_stop_unenforceable_event(task, client_name, lane, gap, reason)
    return True
