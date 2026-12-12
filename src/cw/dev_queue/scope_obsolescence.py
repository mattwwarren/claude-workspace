"""Proof that a merged blocker cleared a plan scope drift park (#4042).

A retry of the unchanged signed plan is allowed only when the recorded blocker
PR explains the park. The proof measures the pinned head twice, against the base
tip read when the blocker was bound and against the base tip read now, each with
scope gate 2's own comparison: the base's merge-base with the head, then a plain
``git diff --name-only`` (default rename detection), never a two-dot or
synthetic merge diff. The first verdict must reproduce the park, the second must
pass, and the difference must be the blocker's files.

Every git call is bounded and every unreadable fact refuses. Nothing is
written and no script from the adopted worktree runs: the caller injects the
meter that runs the installed gate script.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, NamedTuple, Protocol

from cw._git import FULL_COMMIT_ID_RE
from cw.dev_queue.scope_recovery_state import ScopeRecoveryNotAppliedError
from cw.gh import branch_head_sha_on_origin, fetch_pr_view, github_pr_url
from cw.merge_probe import (
    PROBE_TIMEOUT_SECONDS,
    GitFailedError,
    already_merged,
    failure_detail,
    git_bounded,
)
from cw.models.scope_recovery import ScopeRetryProof

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from cw.dev_queue.scope_recovery_snapshot import RecoverySnapshot
    from cw.models import TicketTask
    from cw.models.scope_recovery import ScopeMeasurement

_BLOCKER_PR_FIELDS: Final = (
    "state,mergeCommit,baseRefName,headRefOid,files,changedFiles"
)
_GH_TIMEOUT_SECONDS: Final = 10
_MERGED: Final = "MERGED"

_UNVERIFIED: Final = "blocker_unverified"
_UNMERGED: Final = "blocker_unmerged"
_NOT_REPRODUCED: Final = "blocker_not_reproduced"
_STILL_EXCEEDED: Final = "scope_still_exceeded"
_NOT_SOLE: Final = "blocker_not_sole"


class ScopeMeter(Protocol):
    """Measure *touched* against *plan_text* with the installed scope gate."""

    def __call__(
        self, plan_text: str, touched: Sequence[str], *, worktree: Path
    ) -> ScopeMeasurement | None:
        """The gate's verdict, or None when it cannot be measured."""


class _MergedBlocker(NamedTuple):
    """The facts read off a merged blocker PR."""

    merge_commit: str
    head_oid: str
    files: frozenset[str]


class _Side(NamedTuple):
    """The head measured against one base."""

    fork_oid: str
    verdict: ScopeMeasurement


def _oid(value: object) -> str | None:
    if isinstance(value, str) and FULL_COMMIT_ID_RE.fullmatch(value):
        return value
    return None


def _file_paths(entries: object, changed: object) -> frozenset[str] | None:
    """The PR's file paths, or None when the list is unreadable or truncated."""
    if not isinstance(entries, list) or len(entries) != changed:
        return None
    paths = [e.get("path") if isinstance(e, dict) else None for e in entries]
    if not all(isinstance(path, str) for path in paths):
        return None
    return frozenset(str(path) for path in paths)


def _read_blocker(repo: str, number: int, base_branch: str) -> _MergedBlocker:
    """Read the bound PR, which must have merged into the adopted base."""
    try:
        view = fetch_pr_view(
            github_pr_url(repo, number),
            timeout=_GH_TIMEOUT_SECONDS,
            fields=_BLOCKER_PR_FIELDS,
        )
    except UnicodeDecodeError as exc:
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED) from exc
    if view is None:
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED)
    if view.get("state") != _MERGED:
        raise ScopeRecoveryNotAppliedError(_UNMERGED)
    commit = view.get("mergeCommit")
    merge_commit = _oid(commit.get("oid") if isinstance(commit, dict) else None)
    head_oid = _oid(view.get("headRefOid"))
    files = _file_paths(view.get("files"), view.get("changedFiles"))
    if (
        merge_commit is None
        or head_oid is None
        or files is None
        or view.get("baseRefName") != base_branch
    ):
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED)
    return _MergedBlocker(merge_commit, head_oid, files)


def _is_ancestor(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    return already_merged(repo_dir, ancestor, PROBE_TIMEOUT_SECONDS, head=descendant)


def fork_and_touched(repo_dir: Path, base_oid: str, head: str) -> tuple[str, list[str]]:
    """Gate 2's comparison: the merge-base of *base_oid* and *head*, and the
    paths ``git diff --name-only`` lists between that fork and *head*.

    Raises:
        GitFailedError: a git call failed, timed out or printed no fork.
    """
    merge_base = git_bounded(
        repo_dir, ["merge-base", base_oid, head], PROBE_TIMEOUT_SECONDS
    )
    fork = merge_base.stdout.strip()
    if merge_base.returncode != 0 or not FULL_COMMIT_ID_RE.fullmatch(fork):
        raise GitFailedError(failure_detail("merge-base", merge_base))
    diff = git_bounded(
        repo_dir, ["diff", "--name-only", fork, head], PROBE_TIMEOUT_SECONDS
    )
    if diff.returncode != 0:
        raise GitFailedError(failure_detail("diff", diff))
    return fork, [line for line in diff.stdout.splitlines() if line]


def _measure(
    repo_dir: Path,
    base_oid: str,
    head: str,
    *,
    plan_text: str,
    worktree: Path,
    meter: ScopeMeter,
) -> _Side:
    fork, touched = fork_and_touched(repo_dir, base_oid, head)
    verdict = meter(plan_text, touched, worktree=worktree)
    if verdict is None:
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED)
    return _Side(fork, verdict)


def _check_attribution(
    repo_dir: Path, blocker: _MergedBlocker, historical: _Side, fresh: _Side
) -> None:
    """The extras that disappeared must be the blocker's, and all of its.

    Residual extras the gate still allows are permitted outside the blocker's
    files, and the fresh fork must come from the blocker's history.
    """
    before = set(historical.verdict.extra_files)
    after = set(fresh.verdict.extra_files)
    removed = before - after
    if (
        not removed
        or not removed <= blocker.files
        or before & blocker.files & after
        or not _is_ancestor(repo_dir, fresh.fork_oid, blocker.head_oid)
    ):
        raise ScopeRecoveryNotAppliedError(_NOT_SOLE)


def demonstrate_obsolete_blocker(
    task: TicketTask,
    snapshot: RecoverySnapshot,
    *,
    repo_dir: Path,
    repo: str,
    meter: ScopeMeter,
) -> ScopeRetryProof:
    """Prove the park's bound blocker merged and cleared it.

    *snapshot* must be retry-eligible, so it names one binding, the signed plan
    and the owned park. *repo_dir* is a checkout holding the adopted branch and
    base objects, and *repo* the client's ``owner/repo``.

    Raises:
        ScopeRecoveryNotAppliedError: the proof does not hold, or a fact it
            needs cannot be read (``blocker_unverified``).
    """
    owned, bound, plan_text = snapshot.owned, snapshot.bound, snapshot.plan_text
    signature = task.plan_signature
    if (
        owned is None
        or bound is None
        or plan_text is None
        or signature is None
        or signature.scope_policy is None
    ):
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED)
    entry, binding = bound
    if entry.repo.lower() != repo.lower():
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED)
    proof_base, _gh_available = branch_head_sha_on_origin(
        snapshot.base_branch, cwd=repo_dir
    )
    if proof_base is None:
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED)
    blocker = _read_blocker(entry.repo, entry.pr.number, snapshot.base_branch)
    try:
        # The merge must be new since the blocker was bound.
        if not _is_ancestor(repo_dir, blocker.merge_commit, proof_base) or (
            _is_ancestor(repo_dir, blocker.merge_commit, binding.bound_base_oid)
        ):
            raise ScopeRecoveryNotAppliedError(_UNVERIFIED)
        historical, fresh = (
            _measure(
                repo_dir,
                base_oid,
                owned.head_sha,
                plan_text=plan_text,
                worktree=owned.worktree,
                meter=meter,
            )
            for base_oid in (binding.bound_base_oid, proof_base)
        )
        if not historical.verdict.triggered or sorted(
            historical.verdict.extra_files
        ) != sorted(binding.park_extra_files):
            raise ScopeRecoveryNotAppliedError(_NOT_REPRODUCED)
        if fresh.verdict.triggered:
            raise ScopeRecoveryNotAppliedError(_STILL_EXCEEDED)
        _check_attribution(repo_dir, blocker, historical, fresh)
    except GitFailedError as exc:
        raise ScopeRecoveryNotAppliedError(_UNVERIFIED) from exc
    return ScopeRetryProof(
        blocker_repo=entry.repo,
        blocker_pr=entry.pr.number,
        base_branch=snapshot.base_branch,
        bound_base_oid=binding.bound_base_oid,
        proof_base_oid=proof_base,
        bound_fork_oid=historical.fork_oid,
        proof_fork_oid=fresh.fork_oid,
        blocker_head_oid=blocker.head_oid,
        merge_commit=blocker.merge_commit,
        plan_fingerprint=signature.plan_fingerprint,
        review_policy=signature.review_policy,
        scope_policy=signature.scope_policy,
        proof_extra_files=sorted(fresh.verdict.extra_files),
    )
