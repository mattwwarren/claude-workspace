"""Operator stops on commands that place a ticket at a named stage (#4423).

``requeue --stage``, ``add --stage`` and ``add --adopt-pr`` enter a stage
without a finished worker, so no dispatcher park guards them. ADR-0027 counts an
operator's command as the release of the stop before the stage it names, and of
no other stop. A dispatch worker, like any caller that does not say a person
asked, releases none.

Config reads only, no subprocess, so it is safe under the dev-queue lock
(ADR-0019). It is not part of ``cw.stage_stops``: the stops before FINALIZE are
resolved in ``cw.dispatch``, which that leaf must not import.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, NamedTuple

from cw.auto_dev_result import SCOPE_TIER_LARGE
from cw.config import load_effective_config
from cw.exceptions import RequeueStageError
from cw.models import Stage
from cw.stage_stops import STOP_KEYS, is_stage_stopped

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cw.models import ClientConfig, TicketTask


class UnreleasedStop(NamedTuple):
    """The first stage a direct move may not enter, and the stop guarding it."""

    stage: Stage
    key: str


def _guard(task: TicketTask, client_cfg: ClientConfig, entered: Stage) -> str | None:
    """The stop in force before *entered* for *task*, or None."""
    if entered in STOP_KEYS:
        stopped = is_stage_stopped(client_cfg, task.lane, entered)
        return STOP_KEYS[entered] if stopped else None
    if entered is not Stage.FINALIZE:
        return None
    # Deferred: cw.dispatch imports cw.dev_queue at module level.
    dispatch = importlib.import_module("cw.dispatch")
    policy = (task, {task.client: client_cfg}, load_effective_config())
    if dispatch.resolve_hold_finalize(*policy) is not None:
        return "finalize_gate"
    if dispatch.resolve_signoff(*policy) is not None:
        return "signoff"
    return "scope_hint: large" if task.scope_hint == SCOPE_TIER_LARGE else None


def unreleased_stop(
    task: TicketTask,
    client_cfg: ClientConfig,
    stages: Sequence[Stage],
    target: Stage,
    *,
    current: Stage | None,
    operator_release: bool,
) -> UnreleasedStop | None:
    """The first stop a direct move to *target* would cross unreleased.

    The move enters every stage after *current* up to *target*. A None *current*
    is a row being created: it has crossed no stop, and the pipeline's first
    stage has no boundary to hold it at. A same-stage or backward move enters
    nothing. *current* and *target* must be in *stages*.
    """
    start = 1 if current is None else stages.index(current) + 1
    for entered in stages[start : stages.index(target) + 1]:
        if operator_release and entered is target:
            continue
        key = _guard(task, client_cfg, entered)
        if key is not None:
            return UnreleasedStop(entered, key)
    return None


def worker_refusal(task: TicketTask, stop: UnreleasedStop) -> str:
    """The refusal a worker gets. It names no command: releasing is not its job."""
    return (
        f"A dispatch worker cannot cross an operator stop: {stop.key} holds ticket"
        f" '{task.ticket_id}' before stage '{stop.stage.value}'. The operator"
        " releases it."
    )


def refuse_unreleased_add(
    task: TicketTask,
    client_cfg: ClientConfig,
    stages: Sequence[Stage],
    *,
    operator_release: bool,
) -> None:
    """Raise ``RequeueStageError`` when a new row would start past a stop."""
    stop = unreleased_stop(
        task,
        client_cfg,
        stages,
        task.stage,
        current=None,
        operator_release=operator_release,
    )
    if stop is None:
        return
    if not operator_release:
        raise RequeueStageError(worker_refusal(task, stop))
    remedy = (
        f"Add it at stage '{stop.stage.value}'"
        if task.adopted_pr_url is None
        else f"Adopt it with `--stage {stop.stage.value} --review-feedback-file`"
    )
    msg = (
        f"Cannot add ticket '{task.ticket_id}' at stage '{task.stage.value}':"
        f" {stop.key} stops it before '{stop.stage.value}'. {remedy}, or use a"
        " lane without that stop."
    )
    raise RequeueStageError(msg)
