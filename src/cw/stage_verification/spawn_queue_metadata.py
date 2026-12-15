"""The ``queue_metadata`` block a spawn writes to a worker's ``cw-context.json``.

One composer for the pure row serializer
(:func:`cw.context_queue_metadata.build_queue_metadata`) and the spawn-derived
keys, each owned by its own ``with_*`` wrapper in this package. Kept out of
:mod:`cw.spawn` so that module stays under the size ceiling, and out of
:mod:`cw.context_queue_metadata` because the ``with_*`` modules import it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cw.context_queue_metadata import PLAN_OBLIGATIONS_KEY, build_queue_metadata
from cw.models import Stage
from cw.plan_ledger import LedgerUntrustedError, plan_obligations
from cw.stage_verification.impl_merge_conflict import with_merge_conflict
from cw.stage_verification.impl_operator_directions import with_operator_directions
from cw.stage_verification.impl_regress_findings import with_regress_findings

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask

#: The stages that carry the plan obligations; every other stage gets null.
_OBLIGATION_STAGES: Final = frozenset({Stage.IMPL, Stage.REVIEW})


def with_plan_obligations(
    metadata: dict[str, object], task: TicketTask
) -> dict[str, object]:
    """Return *metadata* with ``plan_obligations`` set (#4255).

    ``null`` off the IMPL and REVIEW stages (the ledger is not read), and for a
    row with no ledger or nothing open; ``{text, count}`` for open obligations;
    ``{error: <reason>}`` when the ledger fails a read check, so a consumer can
    tell an unknown list from an empty one.
    """
    value: dict[str, object] | None = None
    if task.stage in _OBLIGATION_STAGES:
        try:
            obligations = plan_obligations(task)
        except LedgerUntrustedError as exc:
            value = {"error": exc.reason}
        else:
            value = obligations.wire() if obligations is not None else None
    return {**metadata, PLAN_OBLIGATIONS_KEY: value}


def queue_metadata_for_spawn(
    task: TicketTask, *, worktree: Path, base_branch: str
) -> dict[str, object]:
    """The full ``queue_metadata`` dict a spawn writes for *task*.

    The row's serialized fields plus every spawn-derived key, each always
    present (null when withheld). *base_branch* is the context's top-level
    ``base_branch``, which the merge-conflict probe measures against.
    """
    metadata = build_queue_metadata(task)
    metadata = with_regress_findings(metadata, task, worktree)
    metadata = with_operator_directions(metadata, task)
    metadata = with_plan_obligations(metadata, task)
    return with_merge_conflict(
        metadata, task, worktree=worktree, base_branch=base_branch
    )
