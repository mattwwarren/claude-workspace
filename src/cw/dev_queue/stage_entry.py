"""The single seam that sets ``TicketTask.stage`` and its entry stamp together.

``enter_stage`` is the only place ``task.stage`` and ``task.stage_entered_at``
are written (GitHub #2155). The stamp is the ISO-8601 UTC whole-second time of
the last stage change, from the shared ``cw.lane_pause`` helpers.

Mirror contract: ``entered_at=None`` means "read the clock". The spawn mirror
in ``cw.dispatch.claim.spawn`` passes the stored row's stamp explicitly, so the
in-memory task carries the value that ``_advance_stage`` just persisted.

Same-stage rule: this helper is unconditional. Callers that can be same-stage
guard on ``old != new`` before calling it, so a same-stage requeue keeps its
original stamp.

Being the one stage writer, it also holds the returned-plan invariant (#4042):
a row whose returned plan awaits a signature enters no stage but HARDEN or PLAN.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Final

from cw.exceptions import CwError
from cw.lane_pause import iso_z, utc_now_seconds
from cw.models import QueueItemStatus, Stage
from cw.models.scope_recovery import awaits_plan_signature, settle_open_retry

if TYPE_CHECKING:
    from cw.models import TicketTask

# The stages a row may enter while its returned plan awaits a signature.
UNSIGNED_PLAN_STAGES: Final[frozenset[Stage]] = frozenset({Stage.HARDEN, Stage.PLAN})
# Entering one of these means an open retry of IMPL has served its purpose.
_PAST_IMPL_STAGES: Final[frozenset[Stage]] = frozenset({Stage.REVIEW, Stage.FINALIZE})


class PlanSignatureHoldError(CwError):
    """A row holding an unsigned returned plan was moved past PLAN.

    ``refused_stage`` is the stage it was refused.
    """

    def __init__(self, task: TicketTask, stage: Stage) -> None:
        self.refused_stage = stage
        approve = (
            f"cw dev-queue approve {shlex.quote(task.ticket_id)}"
            f" -c {shlex.quote(task.client)}"
        )
        super().__init__(
            f"Ticket '{task.ticket_id}' holds a returned plan awaiting signature;"
            f" it cannot enter stage '{stage.value}'. Sign it with `{approve}`."
        )


def enter_stage(
    task: TicketTask,
    stage: Stage,
    *,
    entered_at: str | None = None,
    merged_salvage: bool = False,
) -> None:
    """Set ``task.stage`` and ``task.stage_entered_at`` together.

    ``entered_at`` is used verbatim when given; otherwise the stamp is the
    current UTC time, whole seconds, ``Z`` suffix. Also clears
    ``task.stop_continuations`` (GitHub #2348): the Stop-hook continuation
    cap is per stage, so a real stage entry starts it over. Entering a stage
    past IMPL settles an open scope drift retry.

    ``merged_salvage`` is for a salvage of a confirmed merge and is honored
    only on a COMPLETED row.

    Raises:
        PlanSignatureHoldError: the row holds an unsigned returned plan and
            *stage* is neither HARDEN nor PLAN. Nothing is mutated.
    """
    salvaged = merged_salvage and task.status == QueueItemStatus.COMPLETED
    if (
        awaits_plan_signature(task)
        and stage not in UNSIGNED_PLAN_STAGES
        and not salvaged
    ):
        raise PlanSignatureHoldError(task, stage)
    if stage in _PAST_IMPL_STAGES:
        settle_open_retry(task)
    task.stage = stage
    task.stage_entered_at = (
        entered_at if entered_at is not None else iso_z(utc_now_seconds())
    )
    task.stop_continuations = None
