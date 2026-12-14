"""Pin and restore ``.cw/plan.md`` around the codex IMPL turn (#3920).

The IMPL turn is write-capable and ``.cw/`` is git-excluded, so an edit the turn
makes to the plan is invisible to the diff, survives ``preserve_and_reset`` and
is read back as the "pre-turn" plan by the next run. :func:`pin_plan` records the
plan just before the turn and :func:`restore_plan` puts it back right after, so
gate 2, the next run's file fence and every later reader see the plan cw approved.

A changed plan is not itself a block: the work is judged against the original
plan, and a friction token records the revert. Only a restore that fails is a
park (``impl_failed``), because nothing after it could trust the file.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from cw.atomic import atomic_write_bytes, rotate_backup
from cw.stage_verification.impl_block import IMPL_FAILED, ImplBlock
from cw.stage_verification.posted_text import redact_and_cap

if TYPE_CHECKING:
    from pathlib import Path

_log = logging.getLogger(__name__)

PLAN_RELATIVE: Final = ".cw/plan.md"
PLAN_REVERTED_FRICTION_PREFIX: Final = "impl_plan_edit_reverted: "


@dataclass(frozen=True)
class PlanPin:
    """The plan as it stood before the turn.

    *link* is the ``readlink`` target when the path is a symlink; *data* is the
    bytes read through the path, ``None`` when it is absent.
    """

    link: str | None
    data: bytes | None


def read_plan(worktree: Path) -> str | None:
    """The plan text, ``None`` when it is absent or not UTF-8."""
    try:
        return (worktree / PLAN_RELATIVE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _link_target(plan: Path) -> str | None:
    return str(plan.readlink()) if plan.is_symlink() else None


def _read_bytes(plan: Path) -> bytes | None:
    try:
        return plan.read_bytes()
    except FileNotFoundError:
        return None


def pin_plan(worktree: Path) -> PlanPin:
    """Record the plan before the turn.

    Only an absent plan pins ``data=None``. Any other ``OSError`` propagates, to
    the stage fault handler, before a turn has run.
    """
    plan = worktree / PLAN_RELATIVE
    return PlanPin(link=_link_target(plan), data=_read_bytes(plan))


def _unchanged(plan: Path, pinned: PlanPin) -> bool:
    """Whether the plan is as pinned; a link the turn made is never read."""
    if _link_target(plan) != pinned.link:
        return False
    try:
        # Reading a FIFO with no writer blocks for ever.
        if plan.exists() and not plan.is_file():
            return False
        return _read_bytes(plan) == pinned.data
    except OSError:
        return False


def _failure(why: str) -> ImplBlock:
    return ImplBlock(
        IMPL_FAILED,
        f"the IMPL turn changed {PLAN_RELATIVE} and cw could not restore the "
        f"pre-turn state: {why}. Nothing was committed or pushed; restore "
        f"{PLAN_RELATIVE} by hand before requeueing.",
    )


def _replace(plan: Path, data: bytes | None) -> str:
    """Back up the edit, then write *data* or remove the plan; the backup state."""
    backup = None if plan.is_symlink() else rotate_backup(plan)
    if data is None:
        plan.unlink(missing_ok=True)
    else:
        plan.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(plan, data)
    return "ok" if backup is not None else "none"


def restore_plan(
    worktree: Path, pinned: PlanPin, tokens: list[str]
) -> ImplBlock | None:
    """Put the plan back to *pinned*; ``None`` when it is, a block when it cannot be.

    A changed plan is backed up (best effort, never through a symlink), then
    replaced atomically, so a symlink is replaced and its target never written.
    A plan the turn created is removed. A friction token is appended to *tokens*
    when something was reverted.
    """
    plan = worktree / PLAN_RELATIVE
    # Every probe is inside the try: the turn controls the modes on these paths.
    try:
        if _unchanged(plan, pinned):
            return None
        if plan.parent.is_symlink():
            _log.warning("impl plan restore refused: %s is a symlink", plan.parent)
            return _failure(f"{plan.parent.name} is a symlink")
        kept = _replace(plan, pinned.data)
    except OSError as exc:
        _log.warning("impl plan restore failed: path=%s", plan, exc_info=True)
        return _failure(redact_and_cap(str(exc)))
    _log.warning("impl plan edit reverted: path=%s backup=%s", plan, kept)
    tokens.append(
        f"{PLAN_REVERTED_FRICTION_PREFIX}the turn changed {PLAN_RELATIVE}; cw "
        f"restored the pre-turn state (backup={kept})"
    )
    return None
