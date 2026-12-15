"""The IMPL entry binds and default-branch merge (#3061, RFC 0018 C2).

A repair row carries ``task.review_feedback`` (a review report captured against
an exact head commit). Before any turn, :func:`verify_review_feedback` binds it
to the live PR, the way the claude-native "Review-feedback guard" tells its
agent to: every lookup is live (never a cached PR record) and every mismatch or
failure fails closed as ``impl_failed`` with details beginning
:data:`STALE_PREFIX`.

The local ``HEAD`` must equal ``reviewed_sha``, with one exception, the resumed
attempt (#4354): an earlier attempt on the row committed in this worktree and
stopped before pushing. ``HEAD`` then strictly descends from ``reviewed_sha``,
the PR head is still ``reviewed_sha``, the branch is the PR's, and the worktree
is clean; the bind passes and logs one WARNING naming the commits ahead.

A row under an open plan scope drift retry (#4042) is first bound to the head
and base the retry proof measured (:func:`verify_scope_retry`);
:func:`verify_entry_bindings` runs both binds, in that order, before any merge or
turn.

The default-branch merge is two steps, split because
:func:`cw.stage_verification.baseline.capture_cycle_baseline` refuses a worktree
with ``MERGE_HEAD`` or unmerged paths: :func:`probe_default_branch` is read-only
and runs before the baseline; :func:`merge_default_on_conflict` runs after it,
only when the probe saw a conflict, merges the commit the probe saw and leaves
the conflicts in the tree for the turn to resolve. Every conflicting IMPL row
merges and resolves, repair or not (#4145): a row parked for a conflicting
branch is re-dispatched to resolve it.
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from cw._git import (
    LOCAL_GIT_TIMEOUT_SECONDS,
    commit_range_summary,
    git_output,
    is_ancestor,
    run_git,
)
from cw.gh import fetch_pr_view, fetch_repo_name_with_owner, github_pr_url
from cw.merge_probe import merge_tree, probe_default_merge
from cw.models.scope_recovery import (
    SCOPE_RETRY_STALE_PREFIX,
    SCOPE_RETRY_UNREADABLE_PREFIX,
    impl_retry,
)
from cw.stage_verification.baseline import (
    DirtyStart,
    capture_cycle_baseline,
    unmerged_paths,
)
from cw.stage_verification.impl_block import IMPL_FAILED, ImplBlock
from cw.stage_verification.impl_merge_conflict import named_paths
from cw.stage_verification.posted_text import redact_and_cap, redacted_tail

if TYPE_CHECKING:
    from pathlib import Path

    from cw.models import TicketTask
    from cw.models.review_feedback import ReviewFeedback

_log = logging.getLogger(__name__)

STALE_PREFIX: Final = "review_feedback_stale"
PROBE_UNAVAILABLE: Final = "merge_probe_unavailable"

_PR_FIELDS: Final = "number,headRefOid,headRefName,url"
_GH_TIMEOUT_SECONDS: Final = 30
_MERGE_CONFLICT_RC: Final = 1
_MERGE_CLEAN_RC: Final = 0
_NO_MERGE_HEAD_RC: Final = 1
_ERROR_TAIL_CHARS: Final = 300
#: The release for the overwrite block of :func:`merge_default_on_conflict`. It
#: returns before any merge or turn, so HEAD is still a review feedback's
#: ``reviewed_sha``: a plain re-run applies it, and moving the row out of IMPL by
#: hand would drop it.
_OVERWRITE_BLOCK_RELEASE: Final = (
    "Then a plain `cw dev-queue requeue <T> -c <C>` re-runs IMPL, review feedback"
    " included. The one exception is a row with no review feedback whose open PR it"
    " did not adopt and which already reached REVIEW or FINALIZE. Release that row"
    " by hand: merge the base branch, push, then `cw dev-queue requeue <T> -c <C>"
    " --stage review` (`--stage finalize` on a lane with no review stage)."
)


def _stale(why: str) -> ImplBlock:
    return ImplBlock(
        IMPL_FAILED,
        f"{STALE_PREFIX}: {why}. The feedback was not applied and no turn ran; "
        "re-capture the review against the current PR head.",
    )


def _local_state(worktree: Path) -> tuple[str, str] | None:
    """``(HEAD sha, current branch)``, or ``None`` when git cannot say."""
    try:
        head = git_output(["rev-parse", "HEAD"], cwd=worktree).strip()
        branch = git_output(["branch", "--show-current"], cwd=worktree).strip()
    except (subprocess.CalledProcessError, OSError):
        return None
    return head, branch


def _unclean_why(worktree: Path, tolerated: frozenset[str]) -> str | None:
    """Why *worktree* is not clean, or ``None`` when it is.

    Reuses the cycle baseline's probe (markers, unmerged paths, dirty paths), so
    the bind and the turn's own dirty-start rule agree on what clean means.
    """
    try:
        start = capture_cycle_baseline(worktree, tolerated=tolerated)
    except (subprocess.CalledProcessError, OSError):
        return "the worktree state could not be read"
    if isinstance(start, DirtyStart):
        found = named_paths([*start.markers, *start.unmerged, *start.dirty])
        return f"the worktree is not clean ({found})"
    return None


def _local_head_check(
    worktree: Path,
    feedback: ReviewFeedback,
    view: dict[str, object],
    local: tuple[str, str],
    tolerated: frozenset[str],
) -> tuple[bool, str]:
    """``(holds, why)`` for the local ``HEAD`` against ``reviewed_sha``.

    An equal ``HEAD`` holds with no git call. A different one is a resumed
    attempt only when it strictly descends from ``reviewed_sha`` and the tree is
    clean. The cheap preconditions (PR head, attached HEAD, branch) are checked
    first and report ``(True, "")`` when they fail: each is a later entry of
    :func:`_pr_mismatch` that fails on the same condition and names itself, so a
    descendant ``HEAD`` reports ``holds`` only when the whole bind passes or a
    later entry is certain to fail. The resumed WARNING therefore fires only on
    a passing bind.
    """
    head, branch = local
    sha = feedback.reviewed_sha
    behind = f"local HEAD {head} != reviewed sha {sha}"
    if head == sha:
        return True, behind
    if view.get("headRefOid") != sha or not branch or branch != view.get("headRefName"):
        return True, ""
    ancestry = is_ancestor(worktree, sha, head)
    if ancestry is None:
        return False, f"{behind} (ancestry could not be read)"
    if not ancestry:
        return False, behind
    unclean = _unclean_why(worktree, tolerated)
    if unclean is not None:
        return False, f"local HEAD {head} is ahead of reviewed sha {sha} but {unclean}"
    return True, behind


def _warn_resumed(worktree: Path, sha: str, head: str) -> None:
    ahead = "; ".join(commit_range_summary(worktree, sha, head).splitlines())
    _log.warning(
        "review feedback bound to a resumed attempt: local HEAD %s is ahead of "
        "reviewed sha %s (unpushed commits: %s)",
        head,
        sha,
        ahead,
    )


def _pr_mismatch(
    feedback: ReviewFeedback,
    view: dict[str, object],
    local: tuple[str, str],
    head_check: tuple[bool, str],
) -> str | None:
    """Why the live PR view and the local worktree do not match *feedback*."""
    _head, branch = local
    checks = (
        (
            view.get("number") == feedback.pr_number,
            f"live PR number {view.get('number')!r} != {feedback.pr_number}",
        ),
        (
            view.get("url") == github_pr_url(feedback.repo, feedback.pr_number),
            f"live PR url {view.get('url')!r} does not identify the PR",
        ),
        (
            view.get("headRefOid") == feedback.reviewed_sha,
            f"live PR head {view.get('headRefOid')!r} != reviewed sha "
            f"{feedback.reviewed_sha}",
        ),
        head_check,
        (bool(branch), "HEAD is detached"),
        (
            branch == view.get("headRefName"),
            f"current branch {branch!r} != PR head ref {view.get('headRefName')!r}",
        ),
    )
    return next((why for holds, why in checks if not holds), None)


def _bind_mismatch(
    feedback: ReviewFeedback, worktree: Path, tolerated: frozenset[str]
) -> str | None:
    """Why *feedback* does not bind to the live PR and worktree, else ``None``.

    A passing bind on a ``HEAD`` ahead of ``reviewed_sha`` (a resumed attempt)
    logs the one WARNING here, after every check has held.
    """
    repo = fetch_repo_name_with_owner(timeout=_GH_TIMEOUT_SECONDS, cwd=worktree)
    if repo is None:
        return "the live repository could not be read (gh repo view)"
    if repo != feedback.repo:
        return f"live repository {repo!r} != feedback repo {feedback.repo!r}"
    view = fetch_pr_view(
        github_pr_url(feedback.repo, feedback.pr_number),
        timeout=_GH_TIMEOUT_SECONDS,
        fields=_PR_FIELDS,
        cwd=worktree,
    )
    if view is None:
        return "the live PR could not be read (gh pr view)"
    local = _local_state(worktree)
    if local is None:
        return "the local HEAD and branch could not be read"
    head_check = _local_head_check(worktree, feedback, view, local, tolerated)
    why = _pr_mismatch(feedback, view, local, head_check)
    if why is None and local[0] != feedback.reviewed_sha:
        _warn_resumed(worktree, feedback.reviewed_sha, local[0])
    return why


def verify_review_feedback(
    task: TicketTask, worktree: Path, *, tolerated: frozenset[str] = frozenset()
) -> ImplBlock | None:
    """Bind *task*'s review feedback to the live PR; ``None`` when it holds.

    Rows without feedback skip the bind. Live ``gh repo view`` must equal
    ``feedback.repo``; live ``gh pr view`` (by URL, so ``gh`` infers the repo)
    must return the PR number and URL, a ``headRefOid`` equal to
    ``reviewed_sha``, and a ``headRefName`` equal to the current branch. The
    local ``HEAD`` must equal ``reviewed_sha``, or be a resumed attempt (#4354):
    strictly descending from it, with a clean worktree (*tolerated* paths aside)
    and the PR head and branch as above; that logs one WARNING naming the
    commits ahead. Any other mismatch or lookup failure is ``impl_failed``.
    """
    feedback = task.review_feedback
    if feedback is None:
        return None
    why = _bind_mismatch(feedback, worktree, tolerated)
    return _stale(why) if why is not None else None


def _retry_block(prefix: str, why: str) -> ImplBlock:
    return ImplBlock(
        IMPL_FAILED,
        f"{prefix}: {why}. No turn ran and nothing was written.",
    )


def _origin_tips(worktree: Path, refs: tuple[str, ...]) -> dict[str, str] | None:
    """``ref -> tip`` for the *refs* origin lists, or None when it cannot say."""
    try:
        listed = run_git(
            ["ls-remote", "origin", *refs],
            cwd=worktree,
            capture_output=True,
            timeout=_GH_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if listed.returncode != 0:
        return None
    pairs = (line.split("\t", 1) for line in listed.stdout.splitlines())
    return {pair[1]: pair[0] for pair in pairs if len(pair) > 1}


def verify_scope_retry(task: TicketTask, worktree: Path) -> ImplBlock | None:
    """Bind an open scope drift retry to its head and base; ``None`` when it holds.

    A row with no open IMPL retry is not bound. origin's branch and base tips must
    equal the retry's head and proven base, and the local ``HEAD`` that head. A
    value that differs, a missing ref included, is :data:`SCOPE_RETRY_STALE_PREFIX`;
    a command that failed is :data:`SCOPE_RETRY_UNREADABLE_PREFIX`.
    """
    receipt = impl_retry(task)
    if receipt is None or receipt.proof is None:
        return None
    expected = {
        f"refs/heads/{task.branch}": receipt.head_sha,
        f"refs/heads/{receipt.proof.base_branch}": receipt.proof.proof_base_oid,
    }
    tips = _origin_tips(worktree, tuple(expected))
    local = _local_state(worktree)
    if tips is None or local is None:
        return _retry_block(
            SCOPE_RETRY_UNREADABLE_PREFIX,
            "origin's tips or the local HEAD could not be read",
        )
    observed = [(f"origin {ref}", tips.get(ref), oid) for ref, oid in expected.items()]
    observed.append(("local HEAD", local[0], receipt.head_sha))
    for name, found, oid in observed:
        if found != oid:
            return _retry_block(
                SCOPE_RETRY_STALE_PREFIX, f"{name} is {found!r}, not {oid}"
            )
    return None


def verify_entry_bindings(
    task: TicketTask, worktree: Path, *, tolerated: frozenset[str] = frozenset()
) -> ImplBlock | None:
    """The scope drift retry bind, then the review-feedback bind.

    *tolerated* reaches the review-feedback bind only; the retry bind stays strict.
    """
    return verify_scope_retry(task, worktree) or verify_review_feedback(
        task, worktree, tolerated=tolerated
    )


@dataclass(frozen=True)
class ProbeOutcome:
    """What the read-only default-branch probe found.

    ``merge_commit`` is the ``origin/<base>`` commit that conflicts, ``None``
    when nothing does. ``conflicted_files`` are the paths of that commit.
    """

    friction: tuple[str, ...] = ()
    merge_commit: str | None = None
    conflicted_files: tuple[str, ...] = ()

    @property
    def needs_merge(self) -> bool:
        return self.merge_commit is not None


@dataclass(frozen=True)
class MergeOutcome:
    """A started conflict merge: the merge-side files and the conflicted tree.

    ``merge_files`` are the paths the row's base changed since the merge
    base (cw's merge brought them in, so the turn did not edit them);
    ``growth_tree`` is the conflicted merge-tree oid the growth guard measures
    the turn against. ``conflicted`` are the paths left unmerged in the index.
    """

    merge_files: frozenset[str]
    growth_tree: str
    conflicted: frozenset[str] = frozenset()


def fetch_default_branch(worktree: Path, base_branch: str) -> str | None:
    """``None`` when ``origin/<base_branch>`` was fetched, else why not."""
    try:
        fetched = run_git(
            ["fetch", "origin", base_branch],
            cwd=worktree,
            capture_output=True,
            timeout=LOCAL_GIT_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"git fetch origin {base_branch} did not run: {redact_and_cap(str(exc))}"
    if fetched.returncode != 0:
        tail = redacted_tail(fetched.stderr or "")
        return f"git fetch origin {base_branch} failed: {tail}"
    return None


def probe_default_branch(worktree: Path, *, base_branch: str) -> ProbeOutcome:
    """Would merging ``origin/<base_branch>`` conflict? Read-only; fetches first.

    A failed fetch or an unavailable probe is friction
    (``merge_probe_unavailable: ...``) and no merge. A conflict sets
    ``merge_commit`` to the probed commit, with the conflicted files. It never
    mutates the tree.
    """
    failed = fetch_default_branch(worktree, base_branch)
    if failed is not None:
        return ProbeOutcome(friction=(f"{PROBE_UNAVAILABLE}: {failed}",))
    probe = probe_default_merge(worktree, base_branch)
    if probe.state == "unavailable":
        return ProbeOutcome(
            friction=(f"{PROBE_UNAVAILABLE}: {redact_and_cap(probe.detail)}",)
        )
    if probe.state != "conflict":
        return ProbeOutcome()
    return ProbeOutcome(
        merge_commit=probe.base_sha, conflicted_files=probe.conflicted_files
    )


def _z_paths(worktree: Path, args: list[str]) -> list[str]:
    """The paths a ``-z`` git read lists, unquoted; non-UTF-8 bytes survive."""
    out = git_output(args, cwd=worktree, errors="surrogateescape")
    return [p for p in out.split("\0") if p]


def _clobbered(worktree: Path, path: str, tracked: frozenset[str]) -> str | None:
    """The untracked entry writing *path* would destroy: itself or a parent."""
    for parent in reversed(PurePosixPath(path).parents[:-1]):
        name = str(parent)
        entry = worktree / name
        blocks = entry.is_symlink() or not entry.is_dir()
        if name not in tracked and os.path.lexists(entry) and blocks:
            return name
    if path not in tracked and os.path.lexists(worktree / path):
        return path
    return None


def _merge_writes(worktree: Path, theirs: str) -> list[str] | None:
    """Every path a merge of *theirs* may write; ``None`` if unknown.

    The base side's changes since the merge base, plus every path that differs
    between HEAD and the tree ``git merge-tree`` says the merge writes. Only the
    second names a path a directory rename moves a branch-side file to.
    """
    diff = ["diff", "-z", "--name-only", "--no-renames"]
    merged = merge_tree(worktree, "HEAD", theirs)
    if merged.tree is None:
        return None
    changed = _z_paths(worktree, [*diff, f"HEAD...{theirs}"])
    written = _z_paths(worktree, [*diff, "HEAD", merged.tree])
    return list(dict.fromkeys([*changed, *written]))


def untracked_clobbers(
    worktree: Path, base_branch: str, *, commit: str | None = None
) -> list[str] | None:
    """Untracked (or ignored) entries a merge of ``origin/<base>`` would write over.

    Covers every path :func:`_merge_writes` names, and every parent of it that
    is not a directory. ``git merge`` silently overwrites an ignored file, and
    ``merge --abort`` or a later revert would delete it. ``None`` when git could
    not answer (fail closed). A caller that goes on to merge a resolved *commit*
    passes it, so the check reads that commit and not wherever the ref is now.
    """
    theirs = commit if commit is not None else f"origin/{base_branch}"
    try:
        writes = _merge_writes(worktree, theirs)
        tracked = frozenset(_z_paths(worktree, ["ls-files", "-z"]))
    except (subprocess.CalledProcessError, OSError):
        return None
    if writes is None:
        return None
    found = (_clobbered(worktree, path, tracked) for path in writes)
    return list(dict.fromkeys(name for name in found if name is not None))


def printable(text: str) -> str:
    """*text* with the lone surrogates of non-UTF-8 path bytes escaped."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def merge_default_on_conflict(
    worktree: Path, *, base_branch: str, commit: str
) -> MergeOutcome | ImplBlock:
    """Start ``git merge --no-commit --no-ff <commit>`` leaving conflicts.

    Call only after the clean-start baseline is captured, with the
    ``merge_commit`` :func:`probe_default_branch` found conflicting;
    *base_branch* names it in the block text. Returns the merge-side file set
    (``git diff --name-only HEAD...<commit>``) and the conflicted merge-tree
    oid, or an ``impl_failed`` block when git cannot start the merge or the
    merge would overwrite an untracked worktree file (nothing is merged).

    ``origin/<base_branch>`` is not read again: a sibling worktree can fetch a
    newer base at any moment, and the moved ref may merge cleanly, conflict in
    other files or write paths the overwrite check never saw.
    """
    ref = f"origin/{base_branch}"
    tree = merge_tree(worktree, "HEAD", commit)
    if tree.tree is None:
        return ImplBlock(
            IMPL_FAILED,
            "cannot measure the default-branch merge: "
            + redact_and_cap(tree.detail or tree.status),
        )
    clobbers = untracked_clobbers(worktree, base_branch, commit=commit)
    if clobbers is None:
        return ImplBlock(
            IMPL_FAILED,
            f"git merge {ref} was not started: the paths it would write could "
            "not be listed",
        )
    if clobbers:
        names = named_paths([printable(path) for path in clobbers])
        return ImplBlock(
            IMPL_FAILED,
            f"git merge {ref} was not started: it would overwrite untracked "
            f"worktree file(s): {names}. Move or remove them first. "
            f"{_OVERWRITE_BLOCK_RELEASE}",
        )
    merged = run_git(
        ["merge", "--no-commit", "--no-ff", commit], cwd=worktree, capture_output=True
    )
    if merged.returncode not in {_MERGE_CLEAN_RC, _MERGE_CONFLICT_RC}:
        tail = redact_and_cap(
            (merged.stderr or merged.stdout or "").strip()[-_ERROR_TAIL_CHARS:]
        )
        return ImplBlock(IMPL_FAILED, f"git merge {ref} failed: {tail}")
    names = git_output(
        ["diff", "--name-only", "--no-renames", f"HEAD...{commit}"], cwd=worktree
    )
    return MergeOutcome(
        merge_files=frozenset(line for line in names.splitlines() if line),
        growth_tree=tree.tree,
        conflicted=frozenset(unmerged_paths(worktree)),
    )


def abort_merge(worktree: Path) -> str | None:
    """``git merge --abort`` when ``MERGE_HEAD`` is set; why it failed, else ``None``.

    The probe has three answers, as
    :func:`cw.branch_ahead.merge_in_progress` does: exit 0 aborts, exit 1 means
    there is no merge, and any other exit means git could not say. The last is
    a failure too, or a refused turn could leave ``MERGE_HEAD`` behind with
    nothing reported.

    Never raises. The detail is redacted; the caller words its own report.
    """
    try:
        probe = run_git(
            ["rev-parse", "-q", "--verify", "MERGE_HEAD"],
            cwd=worktree,
            capture_output=True,
            timeout=LOCAL_GIT_TIMEOUT_SECONDS,
        )
        if probe.returncode == _NO_MERGE_HEAD_RC:
            return None
        if probe.returncode != 0:
            tail = redacted_tail(probe.stderr or "")
            return f"git rev-parse MERGE_HEAD exited {probe.returncode}: {tail}"
        done = run_git(
            ["merge", "--abort"],
            cwd=worktree,
            capture_output=True,
            timeout=LOCAL_GIT_TIMEOUT_SECONDS,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return redacted_tail(str(exc))
    if done.returncode == 0:
        return None
    return redacted_tail(f"{done.stdout or ''}\n{done.stderr or ''}")


def abort_leftover_merge(worktree: Path) -> None:
    """Abort a merge a refused turn left after a restore that saw no change.

    A modify/delete conflict can leave HEAD's side in the tree: staging it
    changes nothing against HEAD, so there is nothing to reset while
    ``MERGE_HEAD`` stays set, and a later run would adopt it with no conflicted
    path left to check. Call only when ``preserve_and_reset`` returned ``None``.
    Never raises; a failed abort is logged.
    """
    why = abort_merge(worktree)
    if why is not None:
        _log.warning("codex impl: could not abort the leftover merge: %s", why)
