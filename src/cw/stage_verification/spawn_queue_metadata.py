"""The ``queue_metadata`` block a spawn writes to a worker's ``cw-context.json``.

One composer for the pure row serializer
(:func:`cw.context_queue_metadata.build_queue_metadata`) and the spawn-derived
keys, each owned by its own ``with_*`` wrapper in this package. Kept out of
:mod:`cw.spawn` so that module stays under the size ceiling, and out of
:mod:`cw.context_queue_metadata` because the ``with_*`` modules import it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cw.context_queue_metadata import build_queue_metadata
from cw.stage_verification.impl_merge_conflict import with_merge_conflict
from cw.stage_verification.impl_operator_directions import with_operator_directions
from cw.stage_verification.impl_regress_findings import with_regress_findings

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask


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
    return with_merge_conflict(
        metadata, task, worktree=worktree, base_branch=base_branch
    )
