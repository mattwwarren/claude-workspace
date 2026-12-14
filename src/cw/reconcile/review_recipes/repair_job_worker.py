"""The detached conflict-repair job's entry point (#4269).

Launched by :func:`~cw.reconcile.review_recipes.repair_job.spawn_repair_worker`
as ``python -P -m cw.reconcile.review_recipes.repair_job_worker <slot> <fd>``,
holding the slot lock on *fd* for its whole life. It re-loads the config and
the row, rebuilds the :class:`RepairJob`, and runs the unchanged engine
(:func:`dispatch_repair`) synchronously with no deadline, through
:func:`_run_isolated`. It writes ``result.json`` with whether the tick should
saturate the recipe's latch.

- A row or switch that changed before the job starts is "stale": no event,
  ``saturate=False``.
- A config, clients or queue that cannot be re-loaded at job start is not
  caught: the job exits with the traceback in ``job.log`` and no result, and
  harvest reports ``repair_job_lost`` (transient).
- :func:`_before_push` re-checks the row and the switch and takes a fresh fence
  snapshot just before the disarm and push. A reload failure there becomes
  ``row_changed``, also transient.
- ``SIGINT`` cancels (``repair_job_cancelled``); ``SIGTERM`` / ``SIGHUP``
  interrupt (``repair_job_lost``); either after ``push.json`` exists is
  ``push_outcome_unknown``.

Kept apart from ``repair_job`` so it can import ``core`` without a cycle.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NamedTuple

import yaml

from cw.config import load_effective_clients, load_orchestrator_config
from cw.declared_command import CommandWatch
from cw.dev_queue import load_dev_queue
from cw.exceptions import CwError
from cw.models import QueueItemStatus, resolve_base_branch, resolve_feature_branch
from cw.reconcile.review_recipes._shared import (
    _find_review_task,
    resolve_review_recipe_enabled,
)
from cw.reconcile.review_recipes.core import (
    REPAIR_SPECS,
    _detect_repeat_fire_counts,
    _run_isolated,
)
from cw.reconcile.review_recipes.repair_engine import (
    RepairHooks,
    RepairJob,
    build_repair_job,
    dispatch_repair,
    is_repair_shape,
)
from cw.reconcile.review_recipes.repair_fence import build_fence_snapshot
from cw.reconcile.review_recipes.repair_git import RepairStopError
from cw.reconcile.review_recipes.repair_job import (
    COMMAND_LOG,
    PUSH_FILE,
    RepairJobRequest,
    emit_job_failure,
    read_request,
    write_command,
    write_push,
    write_result,
    write_worker,
)
from cw.repair_disposition import RepairDisposition

if TYPE_CHECKING:
    from collections.abc import Sequence
    from types import FrameType

    from cw.models import ClientConfig, OrchestratorConfig, TicketTask
    from cw.reconcile.review_recipes.repair_engine import RepairSpec
    from cw.reconcile.review_recipes.repair_fence import FenceSnapshot

_logger = logging.getLogger("cw.reconcile.review_recipes")

_HANDLED_SIGNALS: Final = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# Errors a re-load of orchestrator.yaml, clients.yaml or the queue can raise.
_RELOAD_ERRORS: Final = (OSError, CwError, yaml.YAMLError)


class RepairCancelledError(KeyboardInterrupt):
    """A cancel or interrupt signal, raised in the job's main thread."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class _Loaded(NamedTuple):
    config: OrchestratorConfig
    clients: dict[str, ClientConfig]
    task: TicketTask | None


def _on_signal(signum: int, _frame: FrameType | None) -> None:
    """Raise once; later signals are ignored while the job unwinds."""
    for handled in _HANDLED_SIGNALS:
        signal.signal(handled, signal.SIG_IGN)
    raise RepairCancelledError(signum)


def _reload(request: RepairJobRequest) -> _Loaded:
    """The orchestrator config, effective clients and the request's row."""
    config = load_orchestrator_config(create=False)
    clients = load_effective_clients()
    task = _find_review_task(load_dev_queue(), request.ticket_id, request.client)
    return _Loaded(config, clients, task)


def _still_enabled(
    spec: RepairSpec[Any],
    task: TicketTask,
    clients: dict[str, ClientConfig],
    config: OrchestratorConfig,
) -> bool:
    """The master switch, the ticket/lane/default resolver and the client floor."""
    client_cfg = clients.get(task.client)
    return (
        config.review_recipes_enabled
        and resolve_review_recipe_enabled(task, clients, spec.recipe)
        and client_cfg is not None
        and spec.client_opted_in(client_cfg)
    )


def _row_matches(
    request: RepairJobRequest, task: TicketTask, client_cfg: ClientConfig
) -> bool:
    return (
        task.pr_url == request.pr_url
        and resolve_feature_branch(task.ticket_id, client_cfg, task) == request.branch
        and resolve_base_branch(client_cfg, task) == request.base_branch
    )


def _load_job(request: RepairJobRequest) -> RepairJob | None:
    """The job rebuilt from re-loaded state, or None when it went stale.

    A re-load failure propagates on purpose (no result; harvested as lost).
    """
    spec = REPAIR_SPECS[request.recipe]
    loaded = _reload(request)
    task = loaded.task
    client_cfg = loaded.clients.get(request.client)
    if (
        task is None
        or client_cfg is None
        or not is_repair_shape(task)
        or not _row_matches(request, task, client_cfg)
        or not _still_enabled(spec, task, loaded.clients, loaded.config)
    ):
        return None
    return build_repair_job(
        spec,
        task,
        client_cfg=client_cfg,
        session_id=request.session_id,
        config=loaded.config,
        repeat_fire_counts=_detect_repeat_fire_counts(config=loaded.config),
    )


def _could_not_reload(exc: BaseException) -> RepairStopError:
    return RepairStopError(
        RepairDisposition.ROW_CHANGED,
        "could not reload the config, clients or queue before the push"
        f" ({type(exc).__name__}: {exc}); nothing was disarmed or pushed",
    )


def _before_push(
    slot: Path,
    request: RepairJobRequest,
    job: RepairJob,
    expected_sha: str,
    new_sha: str,
) -> FenceSnapshot:
    """Re-validate the row and the switch, then the fresh fence (pre-disarm).

    The ``try`` blocks enclose the re-loads only: :class:`RepairStopError` is a
    ``CwError``, so a wider one would turn ``recipe_disabled`` into
    ``row_changed``.
    """
    try:
        loaded = _reload(request)
    except _RELOAD_ERRORS as exc:
        raise _could_not_reload(exc) from exc
    task = loaded.task
    client_cfg = loaded.clients.get(request.client)
    if (
        task is None
        or client_cfg is None
        or task.status != QueueItemStatus.COMPLETED
        or task.pr_url != request.pr_url
        or resolve_base_branch(client_cfg, task) != request.base_branch
    ):
        raise RepairStopError(
            RepairDisposition.ROW_CHANGED,
            "the row is gone, no longer COMPLETED, or its PR or base changed"
            " while the repair ran; nothing was disarmed or pushed",
        )
    if not _still_enabled(job.spec, task, loaded.clients, loaded.config):
        raise RepairStopError(
            RepairDisposition.RECIPE_DISABLED,
            f"{job.spec.recipe} was disabled while the repair ran; nothing was"
            " disarmed or pushed",
        )
    try:
        fence = build_fence_snapshot(task, client_cfg)
    except _RELOAD_ERRORS as exc:
        raise _could_not_reload(exc) from exc
    write_push(slot, expected_sha, new_sha)
    return fence


def _hooks(slot: Path, request: RepairJobRequest) -> RepairHooks:
    return RepairHooks(
        watch=CommandWatch(
            output_path=slot / COMMAND_LOG,
            on_start=partial(_on_command_start, slot),
        ),
        before_push=partial(_before_push, slot, request),
    )


def _on_command_start(slot: Path, pgid: int, argv0: str) -> None:
    write_command(slot, pgid, argv0)


def _cancelled(slot: Path, request: RepairJobRequest, signum: int) -> None:
    """Record a cancel or interrupt: the failure event first, then the result.

    A failed event write leaves no result, so harvest reports the job as lost.
    """
    name = signal.Signals(signum).name
    pushed = (slot / PUSH_FILE).exists()
    if pushed:
        disposition, saturate = RepairDisposition.PUSH_OUTCOME_UNKNOWN, True
    elif signum == signal.SIGINT:
        disposition, saturate = RepairDisposition.JOB_CANCELLED, True
    else:
        disposition, saturate = RepairDisposition.JOB_LOST, False
    verb = "cancelled" if signum == signal.SIGINT else "interrupted"
    emit_job_failure(slot, request, disposition, cause=f"repair job {verb} by {name}")
    write_result(slot, saturate=saturate)
    _logger.warning(
        "repair_job_cancelled client=%s ticket=%s recipe=%s signal=%s pushed=%s",
        request.client,
        request.ticket_id,
        request.recipe,
        name,
        pushed,
    )


def run_repair_job(slot: Path) -> None:
    """Run the job described by *slot*'s request; write its ``result.json``."""
    request = read_request(slot)
    write_worker(slot, os.getpid())
    try:
        job = _load_job(request)
        if job is None:
            _logger.info(
                "repair_job_stale client=%s ticket=%s recipe=%s",
                request.client,
                request.ticket_id,
                request.recipe,
            )
            write_result(slot, saturate=False)
            return
        _run_isolated(
            partial(dispatch_repair, job, hooks=_hooks(slot, request)),
            ticket_id=job.ticket_id,
            payload_base=job.payload_base,
        )
        # The child's latch starts empty, so this is exactly the engine's call.
        write_result(slot, saturate=job.spec.latch.blocked(job.latch_key))
    except RepairCancelledError as cancel:
        _cancelled(slot, request, cancel.signum)


def main(argv: Sequence[str]) -> None:
    """``<slot> <lock fd>``: hold the lock until the result is written."""
    slot = Path(argv[0])
    lock_fd = int(argv[1])
    # The declared commands this job runs must never inherit the slot lock.
    os.set_inheritable(lock_fd, False)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    for handled in _HANDLED_SIGNALS:
        signal.signal(handled, _on_signal)
    with os.fdopen(lock_fd, encoding="utf-8"):
        run_repair_job(slot)


if __name__ == "__main__":  # pragma: no cover - exercised as a real process
    main(sys.argv[1:])
