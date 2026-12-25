"""Which steps of a lane run on the Codex backend (#4566).

A lane needs the ``codex`` binary for a live stage whose executor backend is
``codex``, and for a clean-mode confirm round that resolves to ``codex``. The
outbox courier (``cw.outbox_drain``) is a client-level posting path, not a lane
route, and is not counted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.executor._resolve import resolve_executor_config, resolve_pipeline_stages
from cw.models import CODEX_BACKEND, Stage
from cw.review_convergence import clean_mode_supported, resolve_confirm_backend

if TYPE_CHECKING:
    from cw.models import ClientConfig, TicketTask

_CONFIRM_ROUTE = "review confirm"


def _confirms_on_codex(
    task: TicketTask, client: ClientConfig, stages: list[Stage]
) -> bool:
    """True when the lane's clean-mode confirm round resolves to codex."""
    if not client.review.is_clean or Stage.REVIEW not in stages:
        return False
    loop = resolve_executor_config(Stage.REVIEW, task, client).backend
    confirm = resolve_confirm_backend(client.review.confirm_backend, loop)
    return clean_mode_supported(loop) and confirm.name == CODEX_BACKEND


def codex_routed_steps(task: TicketTask, client: ClientConfig) -> list[str]:
    """The steps of *task*'s lane that run on codex, in pipeline order."""
    stages = resolve_pipeline_stages(task, client)
    steps = [
        stage.value
        for stage in stages
        if resolve_executor_config(stage, task, client).backend == CODEX_BACKEND
    ]
    if _confirms_on_codex(task, client, stages):
        steps.append(_CONFIRM_ROUTE)
    return steps
