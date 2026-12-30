"""The Plan Soundness station's optional-document waiver (RFC 0024 D-P7, #4250).

A Soundness reviewer that finds a repository document *confirmed missing* may
degrade on it without blocking the plan: the plan is not unsound because the
repository has no ``ARCHITECTURE.md`` to check it against. Every other degraded
reason, and every missing document not in :data:`OPTIONAL_REPOSITORY_DOCUMENTS`,
still blocks.

"Confirmed missing" is decided by cw, never by model text. A document is
missing only when its name is one of the constant's entries, the worktree is a
directory, ``lstat`` raises exactly ``FileNotFoundError`` for it, and ``HEAD``
does not track it (``git ls-tree`` prints nothing). The last check keeps a
tracked file that is merely absent from disk, a sparse checkout or an
uncommitted deletion, from passing as missing.
"""

from __future__ import annotations

import logging
import subprocess
from typing import TYPE_CHECKING, Final

from cw._git import LOCAL_GIT_TIMEOUT_SECONDS, git_output
from cw.codex_plan._soundness_schema import PlanSoundnessDocument
from cw.codex_review import PLAN_SOUNDNESS_REVIEWER_ROLE

if TYPE_CHECKING:
    from pathlib import Path

    from cw.review_findings import (
        RejectedFinding,
        ReviewerFindingsDocument,
        ReviewerRunFailure,
    )

_log = logging.getLogger(__name__)

#: The repository documents a Soundness reviewer may waive when confirmed
#: missing. Names are repository-root relative and match exactly.
OPTIONAL_REPOSITORY_DOCUMENTS: Final[tuple[str, ...]] = ("ARCHITECTURE.md",)


def _absent_from_head(worktree: Path, name: str) -> bool:
    """True when ``HEAD`` does not track *name*. Any git failure reads as tracked."""
    try:
        listed = git_output(
            ["ls-tree", "--name-only", "HEAD", "--", name],
            cwd=worktree,
            timeout=LOCAL_GIT_TIMEOUT_SECONDS,
        )
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        OSError,
        UnicodeDecodeError,
    ):
        _log.warning("plan soundness waiver: git ls-tree failed for %r", name)
        return False
    return listed == ""


def _confirmed_missing(worktree: Path, name: str) -> bool:
    """True only when *name* is optional and missing from disk and from HEAD."""
    if name not in OPTIONAL_REPOSITORY_DOCUMENTS:
        return False
    if not worktree.is_dir():
        return False
    try:
        (worktree / name).lstat()
    except FileNotFoundError:
        return _absent_from_head(worktree, name)
    except OSError:
        return False
    return False


def _shape_waivable(document: PlanSoundnessDocument) -> bool:
    """Degraded, NO_ISSUES, no findings, and only typed missing-document causes."""
    if document.reviewer_role != PLAN_SOUNDNESS_REVIEWER_ROLE:
        return False
    if document.status != "degraded" or document.verdict != "NO_ISSUES":
        return False
    if document.findings:
        return False
    causes = document.degraded_causes
    return bool(causes) and all(
        cause.kind == "missing_document" for cause in causes or ()
    )


def waivable_documents(
    worktree: Path,
    documents: list[ReviewerFindingsDocument],
    failures: list[ReviewerRunFailure],
    rejected: list[RejectedFinding],
) -> tuple[str, ...]:
    """The confirmed-missing optional documents this station waives, or ``()``.

    Non-empty only for exactly one clean-shaped Soundness document: no run
    failure, no rejected item, and every cause a ``missing_document`` that
    :func:`_confirmed_missing` verifies.
    """
    if failures or rejected or len(documents) != 1:
        return ()
    document = documents[0]
    if not isinstance(document, PlanSoundnessDocument) or not _shape_waivable(document):
        return ()
    names = tuple(
        dict.fromkeys(cause.document for cause in document.degraded_causes or ())
    )
    if not all(_confirmed_missing(worktree, name) for name in names):
        return ()
    return names


__all__ = ["OPTIONAL_REPOSITORY_DOCUMENTS", "waivable_documents"]
