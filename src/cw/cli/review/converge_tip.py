"""``cw review converge verify-tip`` and ``finalize`` -- the strict tip check (#2787).

Both commands run one shared tip step, then the engine's strict
:func:`~cw.review_convergence.evaluate_tip` (R22): the tip is accepted only when
the ledger converged, HEAD is the pushed tip, and HEAD is the last clean round's
sha. Any non-merge commit after the last clean round forces another full round,
and so does a merge of ``origin/<default>`` that git would not write itself (a
conflict resolution, a hand edit; ``cw review converge delta-confirm`` can review
just that resolution, see below). A textually clean merge of the default
branch never does, whichever files it touches (#2979, ADR-0022); a client sets
``review.default_merge_tolerance`` false to make every merge force a round.
That tolerated-merge predicate lives in
:mod:`cw.review_convergence` (``_merge_tolerance``), shared with ``converge
init``, ``converge status`` and the dispatch REVIEW staleness gate (#2861), so
all four agree on which moves are tolerated; the commands here are the only
ones that fetch first.

The tip step runs ``git fetch origin <branch>`` BEFORE it reads
``origin/<branch>`` (R28): a stale remote-tracking ref must never pass a head
that is not the PR head, and the finalize session cannot rely on an earlier
fetch. It fails closed, printing a ``rereview_required`` decision with a
``detail`` and exiting 1. A fetch that cannot run (git missing) or fails for any
reason but a missing remote branch (refused credentials, an unreachable remote)
is ``tip_check_fetch_failed`` (#2910): the tip is unverified, not stale. A
branch origin does not have, an unreadable HEAD and an ``origin/<branch>`` that
does not resolve after the fetch are ``head_not_origin_tip``. Nothing is
written: ``finalize`` does NOT demote the ledger for either, because an
unverifiable tip is not evidence of a stale one and a full round cannot cure a
network or push fault.

When a move past the last clean round is rejected, the ``detail`` names why
(``verify-tip: not a clean merge of origin/<default>: <reason>``, where the
reason is :func:`~cw.review_convergence.default_merge_rejection`'s, such as
``not_textually_clean <sha7>``), so a stale-despite-a-clean-merge tip can be
diagnosed from the JSON alone. For ``not_textually_clean`` alone, ``verify-tip``
(never ``finalize``) also asks
:func:`~cw.review_convergence.assess_resolution_round` whether ``cw review
converge delta-confirm`` could review just that resolution, and adds
``delta_confirm_eligible`` and ``resolution_files`` when it could (#2980). The
``detail`` is unchanged; eligibility is advisory, read from the cw-context
tolerance, and only a re-run ``verify-tip`` accepts the tip. Plain commits
after the last clean round get the same advisory keys, `delta_confirm_eligible`
and `autofix_files`, from a git-shape check alone (#3729); `delta-confirm`
proves them.

A merge of default-branch commits newer than the
local ``origin/<default>`` (made by a human or GitHub's "Update branch") reads
``non_merge_commit``, ``second_parent_not_on_default`` or ``no_default_ref``
only because that ref is stale: for those three reasons alone the step runs one
bounded ``git fetch origin <default>`` (with an explicit refspec, so a
single-branch clone gets its tracking ref) and asks again once; a failed fetch
keeps the stale verdict.

Exit codes: 0 the tip is accepted; 1 ``rereview_required`` /
``confirm_required`` (the decision JSON is on stdout) or a ``CwError`` such as an
unreadable ledger (one-line message); 2 a Click usage error. Neither command
takes ``--default-branch``: the default branch comes from the worktree's
cw-context.
"""

from __future__ import annotations

import dataclasses
import subprocess
from dataclasses import dataclass
from typing import TYPE_CHECKING, NamedTuple, NoReturn

import click

from cw._git import MISSING_REMOTE_REF_MARKER, git_output, run_git
from cw.autofix_only import autofix_files
from cw.cli._base import handle_errors
from cw.cli.review.converge import (
    converge,
    emit_json,
    ledger_option,
    load_ledger_or_none,
    merge_tolerance,
    worktree_option,
)
from cw.exceptions import CwError
from cw.merge_probe import PROBE_TIMEOUT_SECONDS
from cw.review_convergence import (
    AUTOFIX_FILES_KEY,
    DEFAULT_MERGE_TOLERATED_KEY,
    DELTA_CONFIRM_ELIGIBLE_KEY,
    REJECT_NOT_TEXTUALLY_CLEAN,
    RESOLUTION_FILES_KEY,
    TIP_CHECK_FETCH_FAILED,
    TipVerdict,
    assess_resolution_round,
    default_merge_rejection,
    demote_for_rereview,
    evaluate_tip,
    finalize_ready,
    friction_lines,
    is_stale_default_ref_symptom,
    rev_parse_or_none,
    save_ledger,
    sentinel_review_fragment,
)
from cw.review_convergence._models import DECISION_CONFIRM_REQUIRED

if TYPE_CHECKING:
    from pathlib import Path

    from cw.review_convergence import ConvergenceLedger, MergeTolerance, TipReason

_STDERR_TAIL = 300
_BRANCH_HELP = "The branch whose origin tip is checked. Default: the checked-out one."
_NO_CLEAN_ROUND = TipVerdict(decision="rereview_required", reason="no_clean_round")
_HEAD_NOT_ORIGIN_TIP: TipReason = "head_not_origin_tip"


@dataclass(frozen=True)
class _TipCheck:
    """What the shared tip step found: the ledger, the verdict and a failure detail.

    ``default_merge`` is true only when the verdict was accepted because
    everything after the last clean round is a tolerated merge (#2815).
    ``delta_confirm_eligible`` is true only when the move was rejected as
    ``not_textually_clean`` and ``delta-confirm`` could review its one
    resolution, whose changed paths are ``resolution_files`` (#2980), or
    when the move is plain commits that may be autofix output, whose changed
    paths are ``autofix_files`` (#3729).
    """

    ledger: ConvergenceLedger | None
    verdict: TipVerdict
    detail: str | None = None
    default_merge: bool = False
    delta_confirm_eligible: bool = False
    resolution_files: tuple[str, ...] = ()
    autofix_files: tuple[str, ...] = ()


def _tail(text: str) -> str:
    collapsed = " ".join(text.split())
    return collapsed[-_STDERR_TAIL:]


def _current_branch(worktree: Path) -> str:
    """The checked-out branch of *worktree*, or a ``CwError`` (detached HEAD)."""
    try:
        branch = git_output(["branch", "--show-current"], cwd=worktree).strip()
    except (subprocess.CalledProcessError, OSError) as exc:
        msg = f"cannot read the current branch in {worktree}: {exc}"
        raise CwError(msg) from exc
    if not branch:
        msg = f"{worktree} has a detached HEAD; pass --branch <name> to name the branch"
        raise CwError(msg)
    return branch


class _TipReadFailure(NamedTuple):
    """Why the tip step could not read the two shas, and the JSON ``detail``."""

    reason: TipReason
    detail: str


def _fetch_failure(stderr: str) -> TipReason:
    """Classify a non-zero ``git fetch origin <branch>`` (#2910).

    A branch origin does not have (never pushed, or deleted) is a push-state
    defect: ``head_not_origin_tip``. Anything else (refused credentials, an
    unreachable or missing remote) left the tip unverified, not stale:
    ``tip_check_fetch_failed``.
    """
    if MISSING_REMOTE_REF_MARKER in stderr:
        return _HEAD_NOT_ORIGIN_TIP
    return TIP_CHECK_FETCH_FAILED


def _fetch_and_read(worktree: Path, branch: str) -> tuple[str, str] | _TipReadFailure:
    """``(head, origin_tip)`` after a by-name fetch, or why they could not be read.

    The branch is fetched by name so the remote's default refspec updates
    ``refs/remotes/origin/<branch>``, which the next ``rev-parse`` reads. No
    ``timeout`` is passed: this runs in a worker session as a CLI subprocess,
    not in the dispatch loop, so the tick's fetch gate (#2910) does not apply
    and cw imposes no kill timer here (ADR-0014); a hung fetch is a queue-peek
    signal.

    A fetch that cannot run, or that fails for any reason but a missing remote
    branch, is ``tip_check_fetch_failed``; a missing remote branch, an
    unreadable HEAD and an ``origin/<branch>`` that does not resolve after a
    successful fetch stay ``head_not_origin_tip``.
    """
    prefix = f"git fetch origin {branch} failed: "
    try:
        fetched = run_git(
            ["fetch", "origin", branch], cwd=worktree, capture_output=True
        )
    except OSError as exc:
        return _TipReadFailure(TIP_CHECK_FETCH_FAILED, f"{prefix}{exc}")
    if fetched.returncode != 0:
        return _TipReadFailure(
            _fetch_failure(fetched.stderr), f"{prefix}{_tail(fetched.stderr)}"
        )
    head = rev_parse_or_none(worktree, "HEAD")
    if head is None:
        return _TipReadFailure(
            _HEAD_NOT_ORIGIN_TIP, f"{prefix}cannot read HEAD in {worktree}"
        )
    origin_tip = rev_parse_or_none(worktree, f"origin/{branch}")
    if origin_tip is None:
        return _TipReadFailure(
            _HEAD_NOT_ORIGIN_TIP,
            f"{prefix}origin/{branch} does not resolve after the fetch",
        )
    return head, origin_tip


def _refresh_default_ref(worktree: Path, default_branch: str) -> bool:
    """One bounded fetch of ``origin/<default>``; ``False`` when it did not succeed.

    Bounded by :data:`~cw.merge_probe.PROBE_TIMEOUT_SECONDS` (the tip step's own
    fetch of the branch is unbounded, ADR-0014; this one only upgrades a stale
    verdict, so a slow remote must not hold the command). A failure or a timeout
    changes nothing: the caller keeps its stale verdict.

    The refspec is explicit. A bare ``git fetch origin <default>`` updates
    ``refs/remotes/origin/<default>`` only where the remote's configured
    refspec already maps it, so in a ``--single-branch`` clone (which tracks
    only the ticket branch) it writes ``FETCH_HEAD`` and leaves the tracking
    ref missing: the ``no_default_ref`` this refresh exists to repair.
    """
    refspec = f"+refs/heads/{default_branch}:refs/remotes/origin/{default_branch}"
    try:
        fetched = run_git(
            ["fetch", "origin", refspec],
            cwd=worktree,
            capture_output=True,
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return fetched.returncode == 0


def _rejection_after_refresh(
    worktree: Path, clean: str, head: str, tolerance: MergeTolerance
) -> str | None:
    """:func:`default_merge_rejection`, re-asked once after refreshing the default ref.

    A clean merge of default-branch commits newer than the local tracking ref
    reads ``non_merge_commit``, ``second_parent_not_on_default`` or
    ``no_default_ref`` only because the ref is stale; those are the cases worth
    a fetch. Every other reason,
    and a fetch that fails, keep the first answer. Never loops.
    """
    rejection = default_merge_rejection(worktree, clean, head, tolerance)
    if rejection is None or not is_stale_default_ref_symptom(rejection):
        return rejection
    if not _refresh_default_ref(worktree, tolerance.base_branch):
        return rejection
    return default_merge_rejection(worktree, clean, head, tolerance)


def _rejected(
    worktree: Path,
    ledger: ConvergenceLedger,
    head: str,
    verdict: TipVerdict,
    rejection: str,
    *,
    tolerance: MergeTolerance,
    assess_resolution: bool,
) -> _TipCheck:
    """The check for a rejected move: its ``detail``, plus eligibility (#2980).

    Only a ``not_textually_clean`` rejection, and only when *assess_resolution*
    (``verify-tip``), asks :func:`assess_resolution_round`; ``finalize`` makes
    no extra git call. The ``detail`` is the same either way.
    """
    detail = (
        f"verify-tip: not a clean merge of origin/{tolerance.base_branch}: {rejection}"
    )
    if not assess_resolution or not rejection.startswith(REJECT_NOT_TEXTUALLY_CLEAN):
        return _TipCheck(ledger, verdict, detail)
    plan = assess_resolution_round(
        ledger, worktree, head_sha=head, tolerance=tolerance
    ).plan
    if plan is None:
        return _TipCheck(ledger, verdict, detail)
    return _TipCheck(
        ledger,
        verdict,
        detail,
        delta_confirm_eligible=True,
        resolution_files=plan.spec.paths,
    )


def _tolerate(
    worktree: Path,
    ledger: ConvergenceLedger,
    shas: tuple[str, str],
    verdict: TipVerdict,
    *,
    assess_resolution: bool,
) -> _TipCheck:
    """Re-evaluate a ``commits_after_clean_round`` verdict under the tolerance.

    A move the tolerance rejects keeps the verdict and gains a ``detail``
    naming the first offending commit and the reason (#2979); with the
    tolerance off (strict) no reason is named. A rejection a stale
    ``origin/<default>`` could cause is re-asked once after one bounded fetch of
    the default branch (:func:`_rejection_after_refresh`); this lock-free path
    is the only one that fetches it. A ``not_textually_clean`` rejection is
    also assessed for ``delta-confirm`` when *assess_resolution* (#2980).
    """
    head, origin_tip = shas
    clean = ledger.last_clean_sha
    if verdict.reason != "commits_after_clean_round" or clean is None:
        return _TipCheck(ledger, verdict)
    tolerance = merge_tolerance(worktree)
    if tolerance is None:
        return _TipCheck(ledger, verdict)
    rejection = _rejection_after_refresh(worktree, clean, head, tolerance)
    if rejection is not None:
        return _rejected(
            worktree,
            ledger,
            head,
            verdict,
            rejection,
            tolerance=tolerance,
            assess_resolution=assess_resolution,
        )
    tolerated = evaluate_tip(
        ledger, head_sha=head, origin_tip_sha=origin_tip, default_merge_only=True
    )
    return _TipCheck(ledger, tolerated, default_merge=tolerated.decision == "accepted")


def _check_tip(
    worktree: Path, ledger_rel: Path, branch: str | None, *, assess_resolution: bool
) -> _TipCheck:
    """The shared tip step of ``verify-tip`` and ``finalize`` (R28).

    Loads the ledger first; one that is not ``finalize_ready`` needs no network
    call. Otherwise fetches, reads the two tips and applies ``evaluate_tip``,
    re-applying it under the #2815 tolerance (read from the worktree's
    cw-context) when only HEAD moved past the last clean round.
    *assess_resolution* is ``verify-tip``'s (``True``) or ``finalize``'s
    (``False``) choice to report ``delta-confirm`` eligibility (#2980).
    """
    ledger = load_ledger_or_none(worktree / ledger_rel)
    if ledger is None or not finalize_ready(ledger):
        return _TipCheck(ledger, _NO_CLEAN_ROUND)
    shas = _fetch_and_read(worktree, branch or _current_branch(worktree))
    if isinstance(shas, _TipReadFailure):
        verdict = TipVerdict(decision="rereview_required", reason=shas.reason)
        return _TipCheck(ledger, verdict, shas.detail)
    head, origin_tip = shas
    verdict = evaluate_tip(ledger, head_sha=head, origin_tip_sha=origin_tip)
    check = _tolerate(
        worktree, ledger, shas, verdict, assess_resolution=assess_resolution
    )
    if assess_resolution:
        return _with_autofix(check, ledger, worktree, head)
    return check


def _with_autofix(
    check: _TipCheck, ledger: ConvergenceLedger, worktree: Path, head: str
) -> _TipCheck:
    """*check*, marked eligible when the move may be autofix-only (#3729).

    Independent of the merge tolerance: a git-shape check only, run for
    ``verify-tip`` when the tip was refused ``commits_after_clean_round`` and
    no resolution round applies. ``delta-confirm`` proves it.
    """
    if (
        check.verdict.reason != "commits_after_clean_round"
        or check.delta_confirm_eligible
    ):
        return check
    files = autofix_files(ledger, worktree, head)
    if files is None:
        return check
    return dataclasses.replace(check, delta_confirm_eligible=True, autofix_files=files)


def _decision_body(
    decision: str,
    reason: str | None,
    detail: str | None = None,
    *,
    default_merge: bool = False,
    resolution_files: tuple[str, ...] | None = None,
    autofix_files: tuple[str, ...] | None = None,
) -> dict[str, object]:
    """The decision JSON; *resolution_files* adds the #2980 eligibility keys.

    *autofix_files* adds the eligibility key with ``autofix_files`` (#3729).
    """
    body: dict[str, object] = {"decision": decision, "reason": reason}
    if detail is not None:
        body["detail"] = detail
    if default_merge:
        body[DEFAULT_MERGE_TOLERATED_KEY] = True
    if resolution_files is not None:
        body[DELTA_CONFIRM_ELIGIBLE_KEY] = True
        body[RESOLUTION_FILES_KEY] = list(resolution_files)
    if autofix_files is not None:
        body[DELTA_CONFIRM_ELIGIBLE_KEY] = True
        body[AUTOFIX_FILES_KEY] = list(autofix_files)
    return body


def _refuse(body: dict[str, object]) -> NoReturn:
    """Print the decision JSON and exit 1."""
    emit_json(body)
    raise click.exceptions.Exit(1)


@converge.command(name="verify-tip")
@worktree_option
@click.option("--branch", default=None, help=_BRANCH_HELP)
@ledger_option
@handle_errors
def converge_verify_tip(worktree: Path, branch: str | None, ledger_rel: Path) -> None:
    """Check that the pushed tip is exactly the last clean round (#2787).

    Fetches `origin <branch>` first, then accepts the tip only when the ledger
    converged, HEAD is the origin tip, and HEAD is the last clean round's sha.
    In clean mode any later non-merge commit needs another full round, and so
    does a merge of `origin/<default>` that git would not write itself (a
    conflict resolution or a hand edit; `cw review converge delta-confirm` can
    review just that resolution, see below). A textually clean merge never does,
    whatever files it touches (off entirely when the context sets
    `review.default_merge_tolerance` false). Takes no --default-branch.

    Prints {"decision": "accepted" | "rereview_required", "reason": null |
    no_clean_round | head_not_origin_tip | commits_after_clean_round |
    tip_check_fetch_failed} (plus a `detail` naming a failed fetch).
    `tip_check_fetch_failed` means origin could not be fetched (refused,
    unreachable, git missing); a branch origin does not have is
    `head_not_origin_tip`. Exits 0 when accepted, 1 otherwise. Never writes:
    an unverifiable tip is not evidence of a stale one.

    Adds `"default_merge_tolerated": true` when HEAD is past the last clean
    round by such tolerated merges only. `converge init` and `status` apply
    the same rule, so they keep such a ledger converged.

    Adds `"delta_confirm_eligible": true` and `"resolution_files": [...]` only
    when the move is rejected as `not_textually_clean <sha7>` and
    `cw review converge delta-confirm` could review it: the cw-context tolerance
    is on, the ledger is converged with an independent confirm, and everything
    after the last clean round is a default-branch merge, exactly one of which
    carries a conflict resolution or a hand edit. `resolution_files` is the
    sorted list of repo-relative paths that resolution changed. Both keys are
    absent otherwise, and the exit code stays 1. Run `delta-confirm`, then
    `verify-tip` again: only that second run accepts the tip. `finalize` never
    adds these keys (it demotes the ledger first, and `delta-confirm` refuses a
    demoted ledger).

    Also adds `"delta_confirm_eligible": true` and `"autofix_files": [...]` (the
    sorted repo-relative paths changed since the last clean round, and no
    `resolution_files`) when the ledger is converged with an independent confirm
    and everything after the last clean round is plain commits with no merge,
    whatever the cw-context tolerance says. This is a git-shape check only: it
    runs no command and reads no repo configuration. `delta-confirm` alone proves
    that those commits are exactly the repo's own lint and format autofix output
    on the last clean sha, and refuses otherwise (the full review round is the
    fallback). `finalize` never adds these keys.

    A rejected move past the last clean round adds a `detail` naming the
    first offending commit and why (`not_textually_clean <sha7>`,
    `non_merge_commit <sha7>`, ...), for diagnosing a tip that reads stale
    despite a clean merge.
    """
    check = _check_tip(worktree, ledger_rel, branch, assess_resolution=True)
    body = _decision_body(
        check.verdict.decision,
        check.verdict.reason,
        check.detail,
        default_merge=check.default_merge,
        resolution_files=(
            check.resolution_files
            if check.delta_confirm_eligible and not check.autofix_files
            else None
        ),
        autofix_files=check.autofix_files or None,
    )
    if check.verdict.decision != "accepted":
        _refuse(body)
    emit_json(body)


@converge.command(name="finalize")
@worktree_option
@click.option("--branch", default=None, help=_BRANCH_HELP)
@ledger_option
@handle_errors
def converge_finalize(worktree: Path, branch: str | None, ledger_rel: Path) -> None:
    """Run the final tip check, then print the sentinel fragment (#2787).

    Runs the same tip step as `verify-tip`. Exits 1 with `decision:
    "confirm_required"` when the ledger has not converged through its confirm
    rule, and with `decision: "rereview_required"` when the tip check fails.
    Only `commits_after_clean_round` (HEAD moved past the last clean sha, a
    review-state defect) demotes the ledger to in_progress so another full round
    runs. `head_not_origin_tip` (not pushed, or pushed behind HEAD) never
    demotes: it is a push-state defect, HEAD is still the reviewed tip, and the
    re-run after the push needs no new round.
    `tip_check_fetch_failed` (origin could not be fetched) never demotes
    either: once the fetch works, a re-run of finalize re-checks the tip.
    A rejected move adds the same `detail` as verify-tip.

    On success prints {"decision": "accepted", "reason": null,
    "final_round_clean_sha": ..., "sentinel_review": <sentinel review
    fragment>, "friction_lines": [...]} and exits 0. The same
    `default_merge_tolerated: true` key is added only when HEAD is past the
    last clean round by tolerated merges only; `final_round_clean_sha` is still
    the reviewed commit.
    """
    check = _check_tip(worktree, ledger_rel, branch, assess_resolution=False)
    ledger = check.ledger
    verdict = check.verdict
    if ledger is None:
        _refuse(_decision_body(verdict.decision, verdict.reason))
    if not finalize_ready(ledger):
        _refuse(_decision_body(DECISION_CONFIRM_REQUIRED, None))
    if verdict.decision != "accepted":
        if verdict.reason == "commits_after_clean_round":
            save_ledger(worktree / ledger_rel, demote_for_rereview(ledger))
        _refuse(_decision_body(verdict.decision, verdict.reason, check.detail))
    body = _decision_body(
        verdict.decision, verdict.reason, default_merge=check.default_merge
    )
    body["final_round_clean_sha"] = ledger.last_clean_sha
    body["sentinel_review"] = sentinel_review_fragment(ledger)
    body["friction_lines"] = friction_lines(ledger)
    emit_json(body)
