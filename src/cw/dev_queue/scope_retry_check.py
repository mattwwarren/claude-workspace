"""Whether an open plan scope drift retry still holds at claim time (#4042).

The pre-spawn gate rereads everything an open ``retry-original-plan`` rests on.
A value that was read and differs means the retry **diverged**: its authority is
over. A value that cannot be read proves nothing either way: the retry is
**unreadable**, its authority stays open and nothing may be written. One
differing value wins over any number of failed reads.

Runs bounded git and gh reads and writes nothing, so call it without a lock.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from cw.dev_queue.plan_signing import installed_scope_policy, read_plan_file
from cw.dev_queue.scope_drift_guard import (
    ScopeGrantNotAppliedError,
    check_adopted_pr_head,
)
from cw.dev_queue.scope_obsolescence import fork_and_touched
from cw.dev_queue.scope_recovery_snapshot import has_prior_grant
from cw.dev_queue.scope_recovery_state import (
    CW_DIRECTORY,
    PLAN_FILE_NAME,
    episode_owner_matches,
    has_peer_row,
    load_park_session,
)
from cw.gh import branch_head_sha_on_origin
from cw.merge_probe import PROBE_TIMEOUT_SECONDS, GitFailedError, git_bounded
from cw.models import TERMINAL_SESSION_STATUSES, resolve_base_branch
from cw.scope_grants import review_policy_fingerprint
from cw.worktree import _git_dir, worktree_path_for

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cw.dev_queue.scope_obsolescence import ScopeMeter
    from cw.models import ClientConfig, TicketTask
    from cw.models.scope_recovery import ScopeRecoveryReceipt, ScopeRetryProof

# ``git symbolic-ref --quiet`` exits 1 on a detached HEAD: a read that differs.
_DETACHED_RC: Final = 1
_HEAD_UNAVAILABLE: Final = "head_unavailable"

# Reasons of a value that was read and differs.
_OWNERSHIP: Final = "ownership_unproven"
_STALE_HEAD: Final = "stale_head"
_BASE_MOVED: Final = "base_moved"
_WORKTREE: Final = "worktree_mismatch"
_PLAN_CHANGED: Final = "plan_changed"
_POLICY_CHANGED: Final = "policy_changed"
# Reasons of a read that failed.
_NO_WORKTREE: Final = "worktree_unreadable"
_NO_PLAN: Final = "plan_unreadable"
_NO_GATE: Final = "scope_gate_unavailable"


class RetryCheck(NamedTuple):
    """The verdict on one open retry. Both None: every read succeeded and matched."""

    diverged: str | None
    unreadable: str | None


class _Finding(NamedTuple):
    reason: str
    diverged: bool


class _Subject(NamedTuple):
    task: TicketTask
    client: ClientConfig
    receipt: ScopeRecoveryReceipt
    proof: ScopeRetryProof
    rows: Sequence[TicketTask]
    repo: str | None
    meter: ScopeMeter

    @property
    def tree(self) -> Path:
        return Path(self.receipt.worktree)


def _differs(reason: str) -> _Finding:
    return _Finding(reason, diverged=True)


def _unread(reason: str) -> _Finding:
    return _Finding(reason, diverged=False)


def _row_identity(subject: _Subject) -> _Finding | None:
    """The row is the one that was retried, and no other row shares its work."""
    if subject.task.created_at != subject.receipt.row_created_at:
        return _differs("owner_changed")
    if has_peer_row(subject.task, subject.rows):
        return _differs(_OWNERSHIP)
    return None


def _park_record(subject: _Subject) -> _Finding | None:
    """The row still owns the park the receipt's session recorded.

    The retry cleared the row's episode fields, so the receipt supplies them.
    """
    task, receipt = subject.task, subject.receipt
    session = load_park_session(receipt.session_id).session
    if session is None:
        return _unread("session_unreadable")
    if not episode_owner_matches(
        task,
        subject.rows,
        session,
        parked_at=receipt.parked_at,
        digest=receipt.blocker_digest,
    ):
        return _differs(_OWNERSHIP)
    if session.status not in TERMINAL_SESSION_STATUSES:
        return _differs("session_not_terminal")
    if str(session.worktree_path) != receipt.worktree:
        return _differs(_WORKTREE)
    return None


def _pin(subject: _Subject) -> _Finding | None:
    """The adoption pin and the base name the row resolves to."""
    if subject.task.adopted_head_sha != subject.receipt.head_sha:
        return _differs(_STALE_HEAD)
    if resolve_base_branch(subject.client, subject.task) != subject.proof.base_branch:
        return _differs(_BASE_MOVED)
    return None


def _live_pr(subject: _Subject) -> _Finding | None:
    """The adopted PR is still open on the pinned head and the proven base."""
    if subject.repo is None:
        return _unread("repository_unresolved")
    try:
        _head, base = check_adopted_pr_head(
            subject.task, subject.receipt.head_sha, subject.repo
        )
    except ScopeGrantNotAppliedError as exc:
        if exc.reason == _HEAD_UNAVAILABLE:
            return _unread(exc.reason)
        return _differs(exc.reason)
    return None if base == subject.proof.base_branch else _differs(_BASE_MOVED)


def _origin_base(subject: _Subject) -> _Finding | None:
    """The origin base is still the tip the proof measured."""
    sha, _gh_available = branch_head_sha_on_origin(
        subject.proof.base_branch, cwd=_git_dir(subject.client)
    )
    if sha is None:
        return _unread("base_unavailable")
    return None if sha == subject.proof.proof_base_oid else _differs(_BASE_MOVED)


def _worktree(subject: _Subject) -> _Finding | None:
    """The originating worktree is the one the next spawn would use."""
    task = subject.task
    if (
        task.branch is None
        or worktree_path_for(subject.client, task.branch) != subject.tree
        or task.worktree_path not in (None, subject.tree)
    ):
        return _differs(_WORKTREE)
    return None


def _checkout(subject: _Subject) -> _Finding | None:
    """The worktree is on the row's branch at the pinned head."""
    try:
        branch = git_bounded(
            subject.tree,
            ["symbolic-ref", "--quiet", "--short", "HEAD"],
            PROBE_TIMEOUT_SECONDS,
        )
        head = git_bounded(subject.tree, ["rev-parse", "HEAD"], PROBE_TIMEOUT_SECONDS)
    except GitFailedError:
        return _unread(_NO_WORKTREE)
    if branch.returncode == _DETACHED_RC or (
        branch.returncode == 0 and branch.stdout.strip() != subject.task.branch
    ):
        return _differs(_WORKTREE)
    if branch.returncode != 0 or head.returncode != 0:
        return _unread(_NO_WORKTREE)
    matches = head.stdout.strip() == subject.receipt.head_sha
    return None if matches else _differs(_STALE_HEAD)


def _plan(subject: _Subject) -> _Finding | None:
    """The signed plan is unchanged, and so is the record that signed it."""
    task = subject.task
    plan = read_plan_file(subject.tree / CW_DIRECTORY / PLAN_FILE_NAME)
    if plan is None:
        return _unread(_NO_PLAN)
    signature = task.plan_signature
    if signature is None or not (
        plan.fingerprint
        == subject.proof.plan_fingerprint
        == signature.plan_fingerprint
        == task.plan_approved_fingerprint
        and plan.files == signature.files
    ):
        return _differs(_PLAN_CHANGED)
    matches = signature.worktree == subject.receipt.worktree
    return None if matches else _differs(_WORKTREE)


def _review_policy(subject: _Subject) -> _Finding | None:
    current = review_policy_fingerprint(subject.client.review)
    if current == subject.proof.review_policy:
        return None
    return _differs(_POLICY_CHANGED)


def _scope_policy(subject: _Subject) -> _Finding | None:
    current = installed_scope_policy(subject.tree)
    if current is None:
        return _unread(_NO_GATE)
    matches = current == subject.proof.scope_policy
    return None if matches else _differs(_POLICY_CHANGED)


def _grants(subject: _Subject) -> _Finding | None:
    signature = subject.task.plan_signature
    if signature is not None and has_prior_grant(subject.task, signature):
        return _differs("prior_grant")
    return None


def _verdict(subject: _Subject) -> _Finding | None:
    """Gate 2's verdict on the proven fork and the pinned head still passes."""
    plan = read_plan_file(subject.tree / CW_DIRECTORY / PLAN_FILE_NAME)
    if plan is None:
        return _unread(_NO_PLAN)
    try:
        _fork, touched = fork_and_touched(
            _git_dir(subject.client),
            subject.proof.proof_fork_oid,
            subject.receipt.head_sha,
        )
    except GitFailedError:
        return _unread("diff_unreadable")
    measured = subject.meter(plan.text, touched, worktree=subject.tree)
    if measured is None:
        return _unread(_NO_GATE)
    return _differs("scope_still_exceeded") if measured.triggered else None


_CHECKS: Final[tuple[Callable[[_Subject], _Finding | None], ...]] = (
    _row_identity,
    _park_record,
    _pin,
    _live_pr,
    _origin_base,
    _worktree,
    _checkout,
    _plan,
    _review_policy,
    _scope_policy,
    _grants,
    _verdict,
)


def check_open_retry(
    task: TicketTask,
    client: ClientConfig,
    receipt: ScopeRecoveryReceipt,
    rows: Sequence[TicketTask],
    *,
    repo: str | None,
    meter: ScopeMeter,
) -> RetryCheck:
    """Reread what the open retry *receipt* rests on.

    *rows* is the whole queue, *repo* the client's ``owner/repo`` slug (None
    when unresolved) and *meter* the installed scope gate.
    """
    if receipt.proof is None:
        return RetryCheck(diverged="blocker_unverified", unreadable=None)
    subject = _Subject(task, client, receipt, receipt.proof, rows, repo, meter)
    unreadable: str | None = None
    for check in _CHECKS:
        finding = check(subject)
        if finding is None:
            continue
        if finding.diverged:
            return RetryCheck(diverged=finding.reason, unreadable=None)
        unreadable = unreadable or finding.reason
    return RetryCheck(diverged=None, unreadable=unreadable)
