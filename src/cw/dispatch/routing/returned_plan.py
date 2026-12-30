"""The routing side of the returned-plan signature hold (#4042).

A row holding a returned plan awaiting signature may not advance past PLAN or
complete on a sentinel. :func:`_intercept_returned_plan` parks it ahead of the
rule table, and :func:`_contain_missed_mover` parks the one row whose routing
reached the stage writer anyway, so a batch of sentinels survives it.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from cw.auto_dev_result import (
    SCOPE_GATED_APPROVAL_STATUSES,
    SCOPE_TIER_SMALL,
    STAGE_SUCCESS_STATUSES,
)
from cw.dev_queue.plan_signing import park_for_plan_signature, returned_plan_review
from cw.dev_queue.refusal import bound_session
from cw.dispatch.productivity import extract_claim_evidence, is_unproductive
from cw.dispatch.routing.plan_post import approval_breadcrumbs
from cw.dispatch.routing.scope_tier import _resolve_scope_tier
from cw.dispatch.routing.stage_walk import _is_earlier_stage_report
from cw.models import Stage
from cw.models.scope_recovery import awaits_plan_signature

if TYPE_CHECKING:
    from cw.dev_queue.stage_entry import PlanSignatureHoldError
    from cw.models import ClientConfig, TicketTask

_log = logging.getLogger("cw.dispatch")


def _intercept_returned_plan(
    task: TicketTask,
    status: str | None,
    last_result: dict[str, object] | None,
    clients: dict[str, ClientConfig],
    *,
    claim_unproductive: bool,
) -> bool:
    """Park an unsigned returned plan ahead of the rule table.

    Covers every outcome that would advance or complete the held row: a
    ``no_op`` at any stage, and a stage success or scope-gated approval at PLAN.
    A scope-gated result that Rule 1 would only park (large tier, or an earlier
    stage report) is left to Rule 1 while the plan is not reviewed. Returns
    True iff the row was parked here.
    """
    at_plan = task.stage == Stage.PLAN and status in (
        STAGE_SUCCESS_STATUSES | SCOPE_GATED_APPROVAL_STATUSES
    )
    if not awaits_plan_signature(task) or not (status == "no_op" or at_plan):
        return False
    client_cfg = clients.get(task.client)
    session = bound_session(task)
    if (
        status in SCOPE_GATED_APPROVAL_STATUSES
        and (
            _resolve_scope_tier(last_result, task) != SCOPE_TIER_SMALL
            or _is_earlier_stage_report(task, last_result, clients)
        )
        and returned_plan_review(task, client_cfg, session).fingerprint is None
    ):
        return False
    park_for_plan_signature(
        task,
        client_cfg,
        session,
        unproductive=claim_unproductive,
        extra_breadcrumbs=approval_breadcrumbs(task, last_result, clients),
    )
    return True


def _contain_missed_mover(
    task: TicketTask,
    last_result: dict[str, object] | None,
    clients: dict[str, ClientConfig],
    exc: PlanSignatureHoldError,
) -> None:
    """Park one row whose routing tried to move an unsigned plan past PLAN."""
    _log.error(
        "plan_signature_missed_mover: ticket=%s client=%s stage=%s",
        task.ticket_id,
        task.client,
        exc.refused_stage.value,
    )
    park_for_plan_signature(
        task,
        clients.get(task.client),
        bound_session(task),
        unproductive=is_unproductive(extract_claim_evidence(last_result)),
        extra_breadcrumbs=approval_breadcrumbs(task, last_result, clients),
    )
