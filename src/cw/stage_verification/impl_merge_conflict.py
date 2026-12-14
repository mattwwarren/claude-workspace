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
- :func:`codex_completion_conflict` is the blocker details for the codex IMPL
  completion, which records its result without ``cw result emit``.

All fail open: a probe that cannot answer logs a warning, and none of them
sets the key, refuses or blocks. Conflicted paths are repository data, so each is passed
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
    from collections.abc import Sequence
    from pathlib import Path

    from cw.auto_dev_result import AutoDevResult
    from cw.models import TicketTask

_log = logging.getLogger(__name__)

#: Cap on the paths ``queue_metadata.merge_conflict.conflicted_files`` carries.
MAX_CONTEXT_FILES: Final = 50
#: Cap on the paths the emit refusal names.
MAX_REFUSAL_FILES: Final = 20
#: Which rows a re-run serves after :func:`codex_completion_conflict` parks
#: ``impl_failed``, and the release for the rest. The turn has moved HEAD, so
#: review feedback no longer binds, and a plain requeue of the park sets no regress
#: marker, so the open-PR gate (``cw.dispatch.pr_gate``) parks a row whose PR is
#: open.
IMPL_BLOCK_RELEASE: Final = (
    "A plain `cw dev-queue requeue <T> -c <C>` re-runs IMPL, except on a row with"
    " review feedback, or with an open PR on a row that already reached REVIEW or"
    " FINALIZE. Release those rows by hand: merge the base branch, push, then"
    " `cw dev-queue requeue <T> -c <C> --stage review` (`--stage finalize` on a"
    " lane with no review stage)."
)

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


def named_paths(paths: Sequence[str]) -> str:
    """The first :data:`MAX_REFUSAL_FILES` *paths*, redacted, then ``(+N more)``."""
    named = ", ".join(redact(path) for path in paths[:MAX_REFUSAL_FILES])
    extra = len(paths) - MAX_REFUSAL_FILES
    return f"{named} (+{extra} more)" if extra > 0 else named


def _conflict_summary(base: str, conflicted: tuple[str, ...]) -> str:
    return (
        f"merging origin/{base} into this branch conflicts in "
        f"{len(conflicted)} file(s): {named_paths(conflicted)}"
    )


def _completion_conflicts(
    result: AutoDevResult, worktree: Path, base: str
) -> tuple[str, ...] | None:
    """HEAD's conflicts with ``origin/<base>``; ``None`` when there are none.

    Never fetches. A probe that cannot answer logs a warning and is ``None``.
    """
    probe = probe_default_merge(worktree, base)
    if probe.state == "unavailable":
        _skipped(result, probe.detail)
        return None
    return probe.conflicted_files if probe.state == "conflict" else None


def codex_completion_conflict(
    result: AutoDevResult, worktree: Path, base: str
) -> str | None:
    """Why the codex IMPL *result* cannot complete, or ``None`` when it can."""
    conflicted = _completion_conflicts(result, worktree, base)
    if conflicted is None:
        return None
    return (
        f"{_conflict_summary(base, conflicted)}. The commits are pushed. The re-run"
        f" merges and resolves them. {IMPL_BLOCK_RELEASE}"
    )


def _refusal_text(base: str, conflicted: tuple[str, ...]) -> str:
    return (
        "cw result emit refused stage_complete at stage2_impl: "
        f"{_conflict_summary(base, conflicted)}. Run `git fetch origin {base}`, "
        f"merge origin/{base} (or finish "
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
    conflicted = _completion_conflicts(result, worktree, base)
    return None if conflicted is None else _refusal_text(base, conflicted)
