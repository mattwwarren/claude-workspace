"""The IMPL merge-conflict cause and completion refusal (#4145).

A FINALIZE that finds its branch conflicting with ``origin/<base>`` aborts the
merge and regresses the row to IMPL. The tree it hands back is clean, so
nothing on the row records why. This module owns the two IMPL-side answers,
both read from a live :func:`cw.merge_probe.probe_default_merge` that never
fetches:

- :func:`with_merge_conflict` sets the spawn-derived
  ``queue_metadata.merge_conflict`` key: for an IMPL row whose HEAD conflicts
  with ``origin/<base>``, ``{base, base_sha, conflicted_files, omitted}``, else
  null. Any IMPL row qualifies, whatever its stage high water: a regressed row,
  a retry, a manual regress or a row the ``branch_behind_main`` gate parked. A
  branch with no commits of its own cannot conflict (its merge base is HEAD,
  so the merge takes the base side), so a fresh row gets null.
- :func:`impl_completion_refusal` is the text ``cw result emit`` refuses a
  ``stage_complete`` at ``stage2_impl`` with while the session worktree's HEAD
  conflicts.

Both fail open: a probe that cannot answer logs a warning and neither sets the
key nor refuses. Conflicted paths are repository data, so each is passed
through :func:`cw._text.redact` and the lists are capped.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from cw._hook_context import _read_cw_context
from cw._text import redact
from cw.context_queue_metadata import MERGE_CONFLICT_KEY, base_branch_from_context
from cw.merge_probe import probe_default_merge
from cw.models import Stage

if TYPE_CHECKING:
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.models import TicketTask

_log = logging.getLogger(__name__)

#: Cap on the paths ``queue_metadata.merge_conflict.conflicted_files`` carries.
MAX_CONTEXT_FILES: Final = 50
#: Cap on the paths the emit refusal names.
MAX_REFUSAL_FILES: Final = 20

_IMPL_STAGE_REACHED: Final = "stage2_impl"
_STAGE_COMPLETE: Final = "stage_complete"
_NO_WORKTREE: Final = "session has no worktree"
_NO_BASE: Final = "cw-context.json names no base branch"


def merge_conflict(
    task: TicketTask | None, *, worktree: Path, base_branch: str
) -> dict[str, object] | None:
    """The ``queue_metadata.merge_conflict`` value for *task*, or ``None``.

    Probes only an IMPL row. ``None`` for no task, any other stage, a branch
    that is up to date or merges cleanly, and an unavailable probe (logged).
    """
    if task is None or task.stage != Stage.IMPL:
        return None
    probe = probe_default_merge(worktree, base_branch)
    if probe.state == "unavailable":
        _log.warning(
            "merge_conflict_probe_unavailable: ticket=%s base=%s detail=%s; "
            "queue_metadata.merge_conflict is null",
            task.ticket_id,
            base_branch,
            probe.detail,
        )
        return None
    if probe.state != "conflict":
        return None
    files = [redact(path) for path in probe.conflicted_files]
    return {
        "base": base_branch,
        "base_sha": probe.base_sha,
        "conflicted_files": files[:MAX_CONTEXT_FILES],
        "omitted": max(0, len(files) - MAX_CONTEXT_FILES),
    }


def with_merge_conflict(
    metadata: dict[str, object],
    task: TicketTask | None,
    *,
    worktree: Path,
    base_branch: str,
) -> dict[str, object]:
    """Return *metadata* with ``merge_conflict`` set (null when none)."""
    value = merge_conflict(task, worktree=worktree, base_branch=base_branch)
    return {**metadata, MERGE_CONFLICT_KEY: value}


def _skipped(result: AutoDevResult, reason: str) -> None:
    _log.warning(
        "impl_completion_merge_check_skipped: ticket=%s reason=%s; "
        "stage_complete accepted unchecked",
        result.ticket_id,
        reason,
    )


def _refusal_text(base: str, conflicted: tuple[str, ...]) -> str:
    files = [redact(path) for path in conflicted]
    named = ", ".join(files[:MAX_REFUSAL_FILES])
    extra = len(files) - MAX_REFUSAL_FILES
    if extra > 0:
        named += f" (+{extra} more)"
    return (
        "cw result emit refused stage_complete at stage2_impl: merging "
        f"origin/{base} into this branch conflicts in {len(files)} file(s): "
        f"{named}. Run `git fetch origin {base}`, merge origin/{base} (or finish "
        "the merge already in progress), resolve every conflict, commit, push and "
        "emit again. If it cannot be resolved, emit status blocked with "
        "blocker.reason impl_failed naming the files."
    )


def impl_completion_refusal(result: AutoDevResult, worktree: Path | None) -> str | None:
    """Why ``cw result emit`` refuses *result*, or ``None`` to accept it.

    Only a ``stage_complete`` at ``stage2_impl`` is checked: the base comes
    from *worktree*'s ``cw-context.json`` and the probe never fetches. A
    missing worktree or base, or a probe that cannot answer, logs a warning
    and accepts.
    """
    if result.status != _STAGE_COMPLETE or result.stage_reached != _IMPL_STAGE_REACHED:
        return None
    if worktree is None:
        _skipped(result, _NO_WORKTREE)
        return None
    base = base_branch_from_context(_read_cw_context(str(worktree)))
    if base is None:
        _skipped(result, _NO_BASE)
        return None
    probe = probe_default_merge(worktree, base)
    if probe.state == "unavailable":
        _skipped(result, probe.detail)
        return None
    if probe.state != "conflict":
        return None
    return _refusal_text(base, probe.conflicted_files)
