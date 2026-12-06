"""ADR-0019 conformance for Rule 5a's finalize regress (#4053).

The finalize regress that stamps ``finalize_regress_merge_conflict_detected``
(``dispatch.routing.stage_failure``, Rule 5a) runs on the shared router
``_apply_sentinel_to_task``, which the Stop hook and the reconcile sweeps call
while holding ``sessions_lock``. Rule 5a must therefore launch no subprocess:
``merge_in_progress`` is a filesystem read and the worktree is resolved with
``verify_checkout=False``.

These tests drive a real linked worktree with a real ``MERGE_HEAD`` through
that router under the lock, with an empty-allowlist lock trace, and assert no
subprocess ran. The control test shows the same trace does catch the old
``git``-backed probes in this exact setup, so the main tests are not vacuous.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cw.auto_dev_result.schema._result import AutoDevResult
from cw.config import get_client, sessions_lock
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.models import DevQueueStore, QueueItemStatus, Stage, TicketTask
from cw.models.branch import resolve_feature_branch
from cw.reconcile._shared._routing import _apply_sentinel_to_task
from cw.result import reconstruct_staged_sentinel
from cw.worktree import _run_git, resolve_task_worktree, worktree_path_for
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._lock_invariants import (
    SUBPROCESS_UNDER_SESSIONS_ALLOWLIST,
    LockTrace,
    install,
)
from tests._reconcile_helpers import _make_terminal_payload
from tests._shared.git_repos import git_in
from tests._shared.session_seeding import _seed_daemon_session

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from cw.models import Session

_CLIENT = "acme"
_TICKET = "GEN-1"
_SID = "stage5a01"
_SIDE = "side"


@pytest.fixture
def trace(monkeypatch: pytest.MonkeyPatch) -> LockTrace:
    """A trace with an empty allowlist, chained in front of the harness's."""
    return install(monkeypatch, allowlist={})


def _assert_no_subprocess(trace: LockTrace) -> None:
    assert SUBPROCESS_UNDER_SESSIONS_ALLOWLIST == {}
    assert trace.subprocess_calls() == ()
    trace.assert_clean()


def _blocked_finalize_sentinel() -> AutoDevResult:
    """A FINALIZE ``agent_block`` at stage4a_merge_gate, the Rule 5a shape."""
    base = _make_terminal_payload("blocked", _TICKET)
    payload = {
        **base,
        "stage_reached": "stage4a_merge_gate",
        "scope": {**base["scope"], "lines_actual": 8},
        "blocker": {"stage": "stage4a_merge_gate", "reason": "agent_block"},
    }
    sentinel = reconstruct_staged_sentinel(payload)
    # A BlockedResult would take _route_blocked_result_to_task and never reach
    # Rule 5a, so a bad payload must fail loudly here, not pass vacuously.
    assert isinstance(sentinel, AutoDevResult)
    return sentinel


def _setup(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    tmp_config_dir: Path,
) -> tuple[Path, Path, Session]:
    """Real client, real linked worktree at the derived path, FINALIZE row.

    Returns ``(repo, wt, session)``: the main checkout, the linked worktree
    where the merge runs, and the daemon session the Stop hook would hold.
    """
    repo = make_git_repo("acme-ws")
    write_clients_yaml(
        ClientSpec(
            _CLIENT,
            workspace_path=repo,
            worktree_base=tmp_path / "wts",
            default_branch="main",
        )
    )
    client = get_client(_CLIENT)
    branch = resolve_feature_branch(_TICKET, client)
    wt = worktree_path_for(client, branch)
    wt.parent.mkdir(parents=True, exist_ok=True)
    git_in(repo, "worktree", "add", "-b", branch, str(wt))

    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=_TICKET,
                    client=_CLIENT,
                    status=QueueItemStatus.RUNNING,
                    session_id=_SID,
                    stage=Stage.FINALIZE,
                    attempts=1,
                )
            ]
        )
    )
    sess = _seed_daemon_session(
        tmp_path,
        tmp_config_dir,
        session_id=_SID,
        client=_CLIENT,
        name=f"{_CLIENT}/auto-dev/{_TICKET}",
        surface_ref="abc12345",
    )
    return repo, wt, sess


def _start_merge(repo: Path, wt: Path) -> None:
    """Leave a real MERGE_HEAD in the linked worktree's admin directory.

    A clean ``--no-commit`` merge of a side branch, so the merge stays open
    and no conflict is needed.
    """
    git_in(repo, "checkout", "-b", _SIDE)
    (repo / "side.txt").write_text("side\n", encoding="utf-8")
    git_in(repo, "add", "side.txt")
    git_in(repo, "commit", "-m", "side")
    git_in(repo, "checkout", "-")
    git_in(wt, "merge", "--no-commit", "--no-ff", _SIDE)


def _row() -> TicketTask:
    return next(t for t in load_dev_queue().tasks if t.ticket_id == _TICKET)


@pytest.mark.parametrize("merge_head", ["present", "absent", "unmeasurable"])
def test_finalize_regress_under_sessions_lock_is_subprocess_free(
    merge_head: str,
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    tmp_config_dir: Path,
    trace: LockTrace,
) -> None:
    repo, wt, sess = _setup(make_git_repo, tmp_path, tmp_config_dir)
    if merge_head in {"present", "unmeasurable"}:
        _start_merge(repo, wt)
    if merge_head == "unmeasurable":
        # MERGE_HEAD stays in the real admin dir, but the .git pointer now
        # names nothing, so the measurement is unmeasurable (None) and the
        # flag must stay False: fail-open, never a stamped merge.
        (wt / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")
    sentinel = _blocked_finalize_sentinel()

    with sessions_lock():
        outcome = _apply_sentinel_to_task(_TICKET, sess, sentinel)

    assert outcome.routed
    row = _row()
    assert row.stage == Stage.IMPL
    assert row.status == QueueItemStatus.PENDING
    assert row.regress_attempts == 1
    assert row.finalize_regress_merge_conflict_detected is (merge_head == "present")
    _assert_no_subprocess(trace)


@pytest.mark.lock_violations_expected("subprocess")
def test_control_git_backed_probes_are_caught_by_this_trace(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    tmp_config_dir: Path,
    trace: LockTrace,
) -> None:
    """Control: the old behaviour (verified resolve plus the rev-parse probe)
    is caught by this exact trace, so the subprocess-free assertions above
    would fail on a regression rather than pass vacuously."""
    _repo, wt, _sess = _setup(make_git_repo, tmp_path, tmp_config_dir)
    with sessions_lock():
        task = _row()
        resolve_task_worktree(task, get_client(_CLIENT))
        _run_git("rev-parse", "--verify", "-q", "MERGE_HEAD", cwd=wt, check=False)

    assert trace.subprocess_calls()
