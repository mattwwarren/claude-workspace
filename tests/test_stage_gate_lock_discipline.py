"""ADR-0019 conformance for the stage-advance gates (#4230).

``_apply_sentinel_to_task`` runs with ``sessions_lock`` held (Stop hook,
``cw spawn close`` and ``complete``, the reconcile sweeps), so every gate it
reaches must launch no subprocess or be forgiven by a ticketed allowlist entry.
These tests drive a real linked worktree through that router under the lock.

The first group traces with an empty allowlist and asserts zero launches. The
second uses the real allowlist and asserts each remaining launch is forgiven by
exactly the module its ticket names. The control shows the trace does catch
git in this setup.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.auto_dev_result.schema._result import AutoDevResult
from cw.config import sessions_lock
from cw.dev_queue import (
    REVIEW_STALENESS_GATE_DISPOSITION,
    UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION,
)
from cw.models import QueueItemStatus, Stage
from cw.reconcile._shared._routing import _apply_sentinel_to_task
from cw.result import reconstruct_staged_sentinel
from cw.worktree import _run_git
from tests._lock_invariants import LockTrace, install
from tests._lock_routing_helpers import (
    TICKET,
    assert_no_subprocess,
    queued_row,
    seed_row,
    setup_routing,
)
from tests._reconcile_helpers import _make_terminal_payload
from tests._review_attestation_helpers import converged_worktree_ledger
from tests._review_convergence_helpers import MAIN_ONLY_FILE, merge_origin_commit
from tests._shared.git_repos import add_bare_origin, commit_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import Session, TicketTask

_STALE_SHA = "a" * 40

type _Setup = Callable[..., tuple[Path, Path, Session]]


@pytest.fixture
def trace(monkeypatch: pytest.MonkeyPatch) -> LockTrace:
    """A trace with an empty allowlist, chained in front of the harness's."""
    return install(monkeypatch, allowlist={})


@pytest.fixture
def routed(
    make_git_repo: Callable[..., Path], tmp_path: Path, tmp_config_dir: Path
) -> _Setup:
    def _make(stage: Stage, **kwargs: object) -> tuple[Path, Path, Session]:
        extra = kwargs.get("client_extra")
        assert extra is None or isinstance(extra, dict)
        return setup_routing(
            make_git_repo, tmp_path, tmp_config_dir, stage=stage, client_extra=extra
        )

    return _make


def _sentinel(
    stage_reached: str, reviewed_sha: str | None, *, status: str = "stage_complete"
) -> AutoDevResult:
    base = _make_terminal_payload(status, TICKET)
    review = {**base["review"], "agents_run": 3}
    if reviewed_sha is not None:
        review["reviewed_sha"] = reviewed_sha
    sentinel = reconstruct_staged_sentinel(
        {
            **base,
            "stage_reached": stage_reached,
            "scope": {**base["scope"], "lines_actual": 8},
            "branch": f"dev/{TICKET}",
            "fork_point_sha": "abc123",
            "commits": ["sha1"],
            "review": review,
        }
    )
    # A BlockedResult never reaches the gates: a bad payload must fail here,
    # not pass vacuously.
    assert isinstance(sentinel, AutoDevResult)
    return sentinel


def _route(session: Session, sentinel: AutoDevResult) -> TicketTask:
    """Route *sentinel* as a lock holder does; return the persisted row."""
    with sessions_lock():
        outcome = _apply_sentinel_to_task(TICKET, session, sentinel)
    assert outcome.routed
    return queued_row()


def _head(wt: Path) -> str:
    return git_in(wt, "rev-parse", "HEAD")


def _assert_parked(row: TicketTask, stage: Stage, disposition: str) -> None:
    assert (row.stage, row.status, row.disposition) == (
        stage,
        QueueItemStatus.BLOCKED_ON_USER,
        disposition,
    )


def _assert_advanced(row: TicketTask, stage: Stage) -> None:
    assert (row.stage, row.status) == (stage, QueueItemStatus.PENDING), row.disposition


# ---------------------------------------------------------------------------
# No subprocess at all (empty allowlist)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("concluded", [False, True])
def test_impl_finalize_regress_gate(
    concluded: bool, routed: _Setup, trace: LockTrace
) -> None:
    _repo, wt, sess = routed(Stage.IMPL)
    seed_row(
        Stage.IMPL,
        finalize_regress_branch_head=_head(wt),
        finalize_regress_merge_conflict_detected=True,
    )
    if concluded:
        commit_tracked_file(wt, "resolved.py")

    row = _route(sess, _sentinel("stage2_impl", None))

    if concluded:
        _assert_advanced(row, Stage.REVIEW)
    else:
        _assert_parked(
            row, Stage.IMPL, UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION
        )
    assert_no_subprocess(trace)


@pytest.mark.parametrize("status", ["stage_complete", "review_pending_approval"])
@pytest.mark.parametrize("current", [True, False], ids=["current", "stale"])
@pytest.mark.parametrize("start", [Stage.REVIEW, Stage.IMPL])
def test_review_staleness_gate(
    status: str, current: bool, start: Stage, routed: _Setup, trace: LockTrace
) -> None:
    """Rule 3 and Rule 1, from a REVIEW row and from an IMPL row walked there."""
    _repo, wt, sess = routed(start)
    reviewed_sha = _head(wt) if current else _STALE_SHA

    row = _route(sess, _sentinel("stage3_review", reviewed_sha, status=status))

    if current:
        _assert_advanced(row, Stage.FINALIZE)
    else:
        _assert_parked(row, Stage.REVIEW, REVIEW_STALENESS_GATE_DISPOSITION)
    assert_no_subprocess(trace)


def test_walk_across_the_review_rung(routed: _Setup, trace: LockTrace) -> None:
    """The walk's REVIEW rung runs no staleness gate, so a stale sha lands."""
    _repo, _wt, sess = routed(Stage.IMPL)

    row = _route(sess, _sentinel("stage4a_merge_gate", _STALE_SHA))

    assert (row.stage, row.status) == (Stage.FINALIZE, QueueItemStatus.COMPLETED)
    assert_no_subprocess(trace)


@pytest.mark.parametrize("stage", [Stage.IMPL, Stage.REVIEW])
def test_foreign_checkout_fails_closed(
    stage: Stage, routed: _Setup, trace: LockTrace
) -> None:
    """HEAD would satisfy each gate, but the worktree is on another branch."""
    _repo, wt, sess = routed(stage)
    git_in(wt, "checkout", "-b", "dev/someone-else")
    if stage is Stage.IMPL:
        seed_row(stage, finalize_regress_branch_head=_STALE_SHA)
        sentinel = _sentinel("stage2_impl", None)
        disposition = UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION
    else:
        sentinel = _sentinel("stage3_review", _head(wt))
        disposition = REVIEW_STALENESS_GATE_DISPOSITION

    _assert_parked(_route(sess, sentinel), stage, disposition)
    assert_no_subprocess(trace)


# ---------------------------------------------------------------------------
# Ticketed exceptions (real allowlist)
# ---------------------------------------------------------------------------


def _assert_forgiven_by(trace: LockTrace, module: str) -> None:
    calls = trace.subprocess_calls()
    assert calls
    assert {c.forgiven_by for c in calls} == {module}


def test_tolerated_merge_check_is_allowlisted(
    routed: _Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, wt, sess = routed(
        Stage.REVIEW, client_extra={"review": {"convergence": "clean"}}
    )
    add_bare_origin(repo)
    commit_tracked_file(wt, "feature.py")
    clean = _head(wt)
    converged_worktree_ledger(wt, clean, TICKET)
    merge_origin_commit(wt, tmp_path / "scratch", "main", MAIN_ONLY_FILE)
    assert _head(wt) != clean
    trace = install(monkeypatch)

    row = _route(sess, _sentinel("stage3_review", clean))

    _assert_advanced(row, Stage.FINALIZE)
    _assert_forgiven_by(trace, "cw.review_convergence._merge_tolerance")


def test_stamped_worktree_empty_diff_check_is_allowlisted(
    routed: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, wt, sess = routed(Stage.REVIEW)
    add_bare_origin(repo)
    commit_tracked_file(wt, "feature.py")
    seed_row(Stage.REVIEW, worktree_path=wt)
    trace = install(monkeypatch)

    row = _route(sess, _sentinel("stage3_review", _head(wt)))

    _assert_advanced(row, Stage.FINALIZE)
    _assert_forgiven_by(trace, "cw.branch_ahead")


def test_reftable_fallback_is_allowlisted(
    routed: _Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A simulated reftable HEAD in a files-backed repo: only the trace counts."""
    _repo, wt, sess = routed(Stage.REVIEW)
    git_dir = wt / git_in(wt, "rev-parse", "--git-dir")
    (git_dir / "HEAD").write_text("ref: refs/heads/.invalid\n", encoding="utf-8")
    trace = install(monkeypatch)

    _route(sess, _sentinel("stage3_review", _STALE_SHA))

    _assert_forgiven_by(trace, "cw.git_head")


@pytest.mark.lock_violations_expected("subprocess")
def test_control_git_rev_parse_is_caught_by_this_trace(
    routed: _Setup, trace: LockTrace
) -> None:
    """Control: the old HEAD probe is recorded, so the zero-launch assertions
    above would fail on a regression rather than pass vacuously."""
    _repo, wt, _sess = routed(Stage.REVIEW)
    with sessions_lock():
        _run_git("rev-parse", "HEAD", cwd=wt, check=False)

    (call,) = trace.subprocess_calls()
    assert call.forgiven_by is None
