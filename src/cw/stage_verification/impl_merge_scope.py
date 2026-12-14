"""What a turn over a conflict merge is held to (#4145).

A conflict turn runs on top of a merge, so measured against ``HEAD`` it appears
to have changed every file the base changed. Exempting all of those would let
the turn edit or delete any of them unplanned. Only two things are not the
turn's work: what git's own merge wrote (content equal to the pre-turn merge
tree, ``growth_tree``) and the conflicted files it was asked to resolve. A
merge an earlier run began is measured the same way, so a change that run left
behind beyond git's merge counts as the turn's.

Measuring against the merge tree also shows what neither the ``HEAD`` nor the
fork-point comparison can: a turn that reverts or deletes a change the base
made.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from cw._git import git_output
from cw.stage_verification.baseline import staged_cycle_tree

if TYPE_CHECKING:
    from pathlib import Path

    from cw.stage_verification.baseline import CycleBaseline
    from cw.stage_verification.impl_feedback import MergeOutcome


@dataclass(frozen=True)
class TurnScope:
    """Which paths the fence and gate 2 hold a turn to.

    ``edited`` is the turn's own work and ``exempt`` the touched paths that are
    not. ``merge_edits`` are the ``edited`` paths the base had changed: the
    fence counts them even when they leave no net diff.
    """

    edited: frozenset[str]
    exempt: frozenset[str] = frozenset()
    merge_edits: frozenset[str] = frozenset()


def measure_turn_scope(
    worktree: Path,
    *,
    merge: MergeOutcome | None,
    baseline: CycleBaseline,
    touched: set[str],
) -> TurnScope:
    """Split the turn's work from what the conflict merge brought in.

    Without a merge the turn's work is *touched*. Stages the cycle, as
    :func:`~cw.stage_verification.baseline.cycle_touched_paths` does, so any git
    failure propagates as ``CalledProcessError``.
    """
    if merge is None:
        return TurnScope(frozenset(touched))
    tree = staged_cycle_tree(worktree, baseline.review_artifacts)
    argv = ["diff-tree", "-r", "--name-only", "--no-renames", merge.growth_tree, tree]
    differing = frozenset(
        line for line in git_output(argv, cwd=worktree).splitlines() if line
    )
    edited = differing - merge.conflicted - baseline.review_artifacts
    return TurnScope(
        edited=edited,
        exempt=frozenset(touched) - edited,
        merge_edits=edited & merge.merge_files,
    )
