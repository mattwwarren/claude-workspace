"""The codex FINALIZE conflict paths end to end (#3542).

The same driver-core harness as ``test_codex_finalize_run.py``: a real
sandboxed worktree on a bare origin, a scripted codex runner and ``gh``, and
the real ``classify_merge_conflict.py`` in the per-test HOME. The sibling push
that races the PR lands from the turn callback, after the pre-push probe and
before ``gh pr create``: the real window Step 4c.5 closes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from cw.changelog_sync import ChangelogSync, SyncState
from cw.codex_runner import CodexRunResult
from cw.stage_verification import finalize_changelog_repair as repair
from cw.stage_verification import finalize_conflict_resolve as resolve
from cw.stage_verification.finalize_arm import (
    FREEZE_PREFIX,
    PR_CONFLICTING_PREFIX,
    _refusal,
)
from cw.stage_verification.finalize_changelog_repair import (
    CHANGELOG_UNION_FRICTION,
    RELEASE_CUT_SYNC_FRICTION,
    MergeabilityOutcome,
)
from cw.stage_verification.finalize_result import (
    AUTOMERGE_NOT_ARMED,
    MERGE_CONFLICT_POST_PUSH,
    FinalizeBlock,
    has_pending_description,
)
from tests._codex_review_helpers import (
    install_home_prep_pr_state,
    merge_view,
    moving_changelog_sync,
)
from tests._git_sandbox import run as git_run
from tests._shared.base_branch_builders import ROW_BASE, push_epic_base
from tests._shared.git_repos import (
    commit_tracked_file,
    git_in,
    push_commit_to_origin,
    seed_shared_base,
)
from tests._shared.scope_grant_builders import install_real_guard_script
from tests._tool_fakes import (
    GhReply,
    stub_prep_pr_finalize,
)
from tests.test_codex_finalize_run import (
    _CLEAN,
    _PARK_MISSING,
    BRANCH,
    LARGE_PLAN,
    PR_NUMBER,
    PR_URL,
    Harness,
    _arm_names,
    _based,
    _pr_list,
    _run_handing,
    _view,
    harness,
    stage_events,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

__all__ = ["harness"]

pytestmark = pytest.mark.usefixtures("isolated_backend_layers")

_DOC = "CHANGELOG-notes.md"
_GATE_LOG = "gate-runs.log"
_MERGE_FIELDS = "mergeable,mergeStateStatus"
_READ_BACK = "headRefName,headRefOid,baseRefName,state,autoMergeRequest"
_BIND = "number,url,headRefName,headRefOid,baseRefName,state"
_PR_INFO = {"number": PR_NUMBER, "url": PR_URL, "auto_merge": False, "base": "main"}
_UNARMED_PR_INFO = {"number": PR_NUMBER, "url": PR_URL, "auto_merge": False}


def _script_head(h: Harness, head: str, base: str = "main") -> None:
    """Re-script every gh read that names the PR head and its base."""
    h.head = head
    h.gh.reply(
        "pr",
        "view",
        PR_URL,
        "--json",
        _BIND,
        stdout=_view(headRefOid=head, baseRefName=base),
    )
    h.gh.head = head
    h.gh.reply(
        "pr",
        "view",
        PR_URL,
        "--json",
        _READ_BACK,
        stdout=json.dumps(
            {
                "headRefName": BRANCH,
                "headRefOid": head,
                "baseRefName": base,
                "state": "OPEN",
                "autoMergeRequest": {"mergeMethod": "SQUASH"},
            }
        ),
    )


def _merge_view(h: Harness, mergeable: str, state: str) -> None:
    h.gh.reply(
        "pr",
        "view",
        PR_URL,
        "--json",
        _MERGE_FIELDS,
        stdout=merge_view(mergeable, state),
    )


def _branch_commit(h: Harness, name: str, content: str) -> None:
    """Commit *name* on the branch, push it and re-script gh for the new head."""
    commit_tracked_file(h.worktree, name, content)
    git_in(h.worktree, "push", "origin", BRANCH)
    _script_head(h, h.local_head())


def _racing_turn(h: Harness, tmp_path: Path, name: str, theirs: str) -> None:
    """The turn pushes a sibling commit to origin/main, then answers."""
    side = tmp_path / "side"
    h.turn(during=lambda: push_commit_to_origin(h.origin, "main", side, name, theirs))


def _logging_gates(tmp_path: Path, command: str = "true") -> Path:
    log = tmp_path / _GATE_LOG
    install_home_prep_pr_state(
        tmp_path / "gate-state", ("lint", f"echo run >> {log}; {command}", 5.0)
    )
    return log


def _runs(log: Path) -> int:
    return len(log.read_text(encoding="utf-8").split()) if log.exists() else 0


def _publish_rescripts(
    h: Harness, mergeable: str = "MERGEABLE", *, module: ModuleType = resolve
) -> None:
    """After *module*'s push, GitHub reports the new head and *mergeable*."""
    real_push = module.push_ahead

    def _push(worktree: Path, *, branch: str, head_sha: str) -> object:
        block = real_push(worktree, branch=branch, head_sha=head_sha)
        if block is None:
            _script_head(h, head_sha)
            _merge_view(h, mergeable, "CLEAN" if mergeable == "MERGEABLE" else "DIRTY")
        return block

    h.monkeypatch.setattr(module, "push_ahead", _push)


def _mid_merge(h: Harness) -> bool:
    done = git_run(
        "rev-parse", "-q", "--verify", "MERGE_HEAD", cwd=h.worktree, check=False
    )
    return done.returncode == 0


def test_a_conflicting_default_branch_merge_is_resolved_pushed_and_shipped(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    install_real_guard_script(resolve.CLASSIFIER_SCRIPT_NAME)
    h = harness().trace()
    log = _logging_gates(tmp_path)
    seed_shared_base(h.worktree, BRANCH, _DOC, "base\n")
    _branch_commit(h, _DOC, "base\nours\n")
    pre_merge = h.local_head()
    _racing_turn(h, tmp_path, _DOC, "base\ntheirs\n")
    _merge_view(h, "CONFLICTING", "DIRTY")
    _publish_rescripts(h)

    result = h.run()

    assert result.status == "shipped"
    merged = h.local_head()
    parents = git_in(h.worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()
    assert parents[1] == pre_merge
    assert len(parents) == 3
    body = git_in(h.worktree, "log", "-1", "--format=%B")
    assert resolve.AUTO_RESOLVED_TRAILER in body
    text = (h.worktree / _DOC).read_text(encoding="utf-8")
    assert "ours" in text
    assert "theirs" in text
    assert h.origin_tip() == merged
    assert _runs(log) == 2
    arm_argv = h.arm.calls()[-1]
    assert arm_argv[0] == "arm-automerge"
    assert arm_argv[arm_argv.index("--head-sha") + 1] == merged
    assert resolve.SEMANTIC_RESOLVED in result.friction_highlights
    assert "resolve_path_gates: passed" in result.friction_highlights
    assert h.order.count("run_approval_fence") == 2


def test_an_unsafe_conflict_parks_with_pr_info_and_pushes_nothing(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    install_real_guard_script(resolve.CLASSIFIER_SCRIPT_NAME)
    h = harness()
    _branch_commit(h, "clash.py", "mine = 1\n")
    head, tip = h.local_head(), h.origin_tip()
    _racing_turn(h, tmp_path, "clash.py", "theirs = 2\n")
    _merge_view(h, "CONFLICTING", "DIRTY")

    result, payload = _run_handing(h)

    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == MERGE_CONFLICT_POST_PUSH
    assert "semantic auto-resolve attempted — refused" in result.blocker.details
    assert payload["pr_info"] == _PR_INFO
    assert h.local_head() == head
    assert not _mid_merge(h)
    assert h.origin_tip() == tip
    assert [c[0] for c in h.arm.calls()] == []


def test_a_gate_red_only_after_the_merge_is_reverted(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    install_real_guard_script(resolve.CLASSIFIER_SCRIPT_NAME)
    h = harness()
    _logging_gates(tmp_path, f'test "$(wc -l < {_DOC})" -le 2')
    seed_shared_base(h.worktree, BRANCH, _DOC, "base\n")
    _branch_commit(h, _DOC, "base\nours\n")
    head, tip = h.local_head(), h.origin_tip()
    _racing_turn(h, tmp_path, _DOC, "base\ntheirs\n")
    _merge_view(h, "CONFLICTING", "DIRTY")

    result = h.run()

    assert result.blocker is not None
    assert result.blocker.reason == MERGE_CONFLICT_POST_PUSH
    assert "but gate lint failed" in result.blocker.details
    assert "; reverted" in result.blocker.details
    assert h.local_head() == head
    assert h.origin_tip() == tip
    assert h.arm.calls() == []


def test_a_union_repair_that_moved_head_is_never_resolved_again(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    still = FinalizeBlock(
        MERGE_CONFLICT_POST_PUSH,
        f"{PR_URL} is not mergeable after the push (mergeable=CONFLICTING, "
        "mergeStateStatus=DIRTY); still DIRTY after one CHANGELOG union merge",
        retry_eligible=True,
    )

    def _repair(*_a: Any, **_k: Any) -> MergeabilityOutcome:
        return MergeabilityOutcome(still, [], h.head)

    def _never(*_a: Any, **_k: Any) -> object:
        msg = "the resolver must not run after a union merge"
        raise AssertionError(msg)

    h.monkeypatch.setattr(
        "cw.codex_finalize._ship.check_mergeability_repairing", _repair
    )
    h.monkeypatch.setattr("cw.codex_finalize._ship.resolve_post_push_conflict", _never)
    head = h.local_head()

    result, payload = _run_handing(h)

    assert result.blocker is not None
    assert result.blocker.details == still.details
    assert payload["pr_info"] == _PR_INFO
    assert h.local_head() == head


def test_a_refused_changelog_repair_is_never_followed_by_a_merge(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h, _ = _based(harness, ROW_BASE)
    push_epic_base(h.worktree)
    log = _logging_gates(tmp_path)
    head, tip = h.local_head(), h.origin_tip()
    # The base moves while the turn runs, so a bare merge would have work to do.
    side = tmp_path / "side"
    h.turn(
        during=lambda: push_commit_to_origin(
            h.origin, ROW_BASE, side, "sibling.py", "x = 1\n"
        )
    )
    _merge_view(h, "CONFLICTING", "DIRTY")

    def _refused(*_a: Any, **_k: Any) -> ChangelogSync:
        return ChangelogSync(
            SyncState.REFUSED,
            None,
            head,
            "changelog_released_section_touched",
            (),
            (),
            "released section(s) 1.0.0 would change",
        )

    h.monkeypatch.setattr(repair, "sync_changelog", _refused)

    result, payload = _run_handing(h)

    assert result.blocker is not None
    assert result.blocker.reason == MERGE_CONFLICT_POST_PUSH
    assert result.blocker.details.endswith(
        "changelog-sync refused (changelog_released_section_touched): released "
        "section(s) 1.0.0 would change; no merge attempted: the CHANGELOG repair "
        "refused to merge origin/epic/x"
    )
    assert payload["pr_info"] == {**_PR_INFO, "base": ROW_BASE}
    assert h.local_head() == head
    assert h.origin_tip() == tip
    assert _runs(log) == 1
    assert h.arm.calls() == []


@pytest.mark.parametrize(
    ("decision", "status"),
    [("clean", "shipped"), ("continue", "review_pending_approval")],
)
def test_clean_mode_runs_the_delta_confirm_round_before_the_arm(
    harness: Callable[..., Harness], decision: str, status: str
) -> None:
    h = harness()
    h.turn()
    eligible = GhReply(
        1,
        json.dumps(
            {
                "decision": "rereview_required",
                "reason": "commits_after_clean_round",
                "delta_confirm_eligible": True,
                "resolution_files": [_DOC],
            }
        ),
    )
    h.set_cw("review converge config", _CLEAN)
    h.set_cw(
        "review converge verify-tip", [GhReply(0, "{}"), eligible, GhReply(0, "{}")]
    )
    h.set_cw(
        "review converge confirm-job delta",
        [
            GhReply(75, "", "CONFIRM_JOB_ID=job-1\n"),
            GhReply(0, json.dumps({"decision": decision})),
        ],
    )

    result = h.run()

    assert result.status == status
    if status == "review_pending_approval":
        assert any(
            "delta confirm: findings" in entry for entry in result.friction_highlights
        )
        assert "arm-automerge" not in [c[0] for c in h.arm.calls()]
    else:
        assert [c[0] for c in h.arm.calls()][-1] == "arm-automerge"


def test_a_dirty_reused_pr_makes_no_merge_and_says_so(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))
    _merge_view(h, "CONFLICTING", "DIRTY")
    head = h.local_head()

    result, payload = _run_handing(h)

    assert result.blocker is not None
    assert result.blocker.reason == MERGE_CONFLICT_POST_PUSH
    assert result.blocker.details.endswith(
        "; no merge attempted: cw resolves only on a run that created the PR or "
        "found its description pending"
    )
    assert payload["pr_info"] == _PR_INFO
    assert h.local_head() == head


def test_an_adopted_row_with_a_red_reuse_gate_is_agent_block(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    h = harness(task_updates={"branch": BRANCH})
    install_home_prep_pr_state(
        tmp_path / "gate-state", ("lint", "echo nope; [ ! -f feature.py ]", 5.0)
    )
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))

    result = h.run()

    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert "reuse-path quality gate `lint`" in result.blocker.details


def test_an_adopted_draft_is_marked_ready_before_the_arm(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"branch": BRANCH})
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))

    result = h.run()

    assert result.status == "shipped"
    # The reuse path releases any CI hold first.
    assert [c[0] for c in h.arm.calls()] == [
        "ci-hold",
        "check-automerge-allowed",
        "ready",
        "arm-automerge",
    ]


def test_an_adopted_draft_that_cannot_be_marked_ready_is_never_armed(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"branch": BRANCH})
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))
    h.arm = stub_prep_pr_finalize(
        Path.home(),
        ready_exit=1,
        ready_stdout=json.dumps(
            {
                "pr_number": PR_NUMBER,
                "status": "failed",
                "flipped": True,
                "gh_exit_code": 1,
                "gh_stderr": "HTTP 403: forbidden",
                "detail": "gh pr ready exited 1; refusing to trust the read-back",
            }
        ),
    )

    result, payload = _run_handing(h)

    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert result.stage_reached == "stage5_post_create"
    assert result.blocker.retry_eligible is True
    assert result.blocker.details == (
        f"adopted draft PR #{PR_NUMBER} could not be marked ready: HTTP 403: forbidden"
    )
    assert payload["pr_info"] == _UNARMED_PR_INFO
    assert [c[0] for c in h.arm.calls()] == [
        "ci-hold",
        "check-automerge-allowed",
        "ready",
    ]


def test_a_ready_call_that_does_not_finish_parks_with_auto_merge_false(
    harness: Callable[..., Harness],
) -> None:
    h = harness(task_updates={"branch": BRANCH})
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))
    unfinished = FinalizeBlock(
        "operator_unavailable",
        "prep_pr_finalize.py ready did not finish: boom",
        retry_eligible=True,
    )
    h.monkeypatch.setattr(
        "cw.codex_finalize._ship.mark_adopted_ready",
        lambda *_a, **_k: (unfinished, []),
    )

    result, payload = _run_handing(h)

    assert result.blocker is not None
    assert result.blocker.reason == "operator_unavailable"
    assert payload["pr_info"] == _UNARMED_PR_INFO
    assert "arm-automerge" not in [c[0] for c in h.arm.calls()]


def test_an_unreadable_mergeability_view_reports_the_created_pr_unarmed(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    h.turn()
    h.gh.reply("pr", "view", PR_URL, "--json", _MERGE_FIELDS, returncode=1)

    result, payload = _run_handing(h)

    assert result.blocker is not None
    assert result.blocker.reason == "operator_unavailable"
    assert payload["pr_info"] == _PR_INFO


def test_a_requeue_after_a_failed_turn_resolves_a_base_conflict_and_ships(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    """#4604: the requeue completes the create, so the resolver may merge."""
    install_real_guard_script(resolve.CLASSIFIER_SCRIPT_NAME)
    h = harness()
    seed_shared_base(h.worktree, BRANCH, _DOC, "base\n")
    _branch_commit(h, _DOC, "base\nours\n")
    h.turn(result=CodexRunResult(returncode=2, stdout="", stderr="boom"))
    assert h.run().status == "blocked"
    assert has_pending_description(h.gh.body)
    assert h.arm.calls() == []

    push_commit_to_origin(h.origin, "main", tmp_path / "s", _DOC, "base\ntheirs\n")
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))
    _merge_view(h, "CONFLICTING", "DIRTY")
    _publish_rescripts(h)
    h.reseed().turn()

    result = h.run()

    assert result.status == "shipped"
    assert len(h.created()) == 1
    assert resolve.AUTO_RESOLVED_TRAILER in git_in(
        h.worktree, "log", "-1", "--format=%B"
    )
    assert resolve.SEMANTIC_RESOLVED in result.friction_highlights
    arm_argv = h.arm.calls()[-1]
    assert arm_argv[0] == "arm-automerge"
    assert arm_argv[arm_argv.index("--head-sha") + 1] == h.local_head()
    assert not has_pending_description(h.gh.body)


_FREEZE_REFUSAL = f"{FREEZE_PREFIX} the release-cut freeze holds this PR"
_UNION_REFUSAL = f"{PR_CONFLICTING_PREFIX} GitHub reports the PR conflicting"


def _arm_calls(h: Harness) -> list[list[str]]:
    return [argv for argv in h.arm.calls() if argv[0] == "arm-automerge"]


def _assert_a_freeze_refusal_is_repaired(h: Harness, arm_names: list[str]) -> None:
    """Refuse the first arm with a freeze, run, and assert the whole repair."""
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_FREEZE_REFUSAL,))
    calls: list[tuple[str, dict[str, Any]]] = []
    h.monkeypatch.setattr(repair, "sync_changelog", moving_changelog_sync(calls))
    _publish_rescripts(h, module=repair)
    old_head = h.local_head()

    result = h.run()

    assert result.status == "shipped"
    assert RELEASE_CUT_SYNC_FRICTION in result.friction_highlights
    assert [base for base, _ in calls] == ["main"]
    assert calls[0][1] == {}
    assert _arm_names(h) == arm_names
    second = _arm_calls(h)[-1]
    new_head = second[second.index("--head-sha") + 1]
    assert new_head != old_head
    assert new_head == h.origin_tip()
    assert h.order[-3:] == ["arm", "run_approval_fence", "arm"]
    assert [e for e in stage_events() if e[0] == "stage.errored"] == []


def test_a_merge_freeze_refusal_is_synced_refenced_and_re_armed(
    harness: Callable[..., Harness],
) -> None:
    _assert_a_freeze_refusal_is_repaired(
        harness().turn().trace(),
        ["check-automerge-allowed", "arm-automerge", "arm-automerge"],
    )


def test_a_reused_pr_repairs_a_merge_freeze_too(
    harness: Callable[..., Harness],
) -> None:
    h = harness().trace()
    h.gh.reply("pr", "list", "--head", BRANCH, stdout=_pr_list("OPEN"))
    # The reuse path releases any CI hold first.
    _assert_a_freeze_refusal_is_repaired(
        h,
        ["ci-hold", "check-automerge-allowed", "arm-automerge", "arm-automerge"],
    )


def test_a_fence_park_after_an_arm_repair_reports_the_unarmed_pr(
    harness: Callable[..., Harness],
) -> None:
    """#4604: the re-fence inside the arm repair parks after the PR exists."""
    h = harness().turn().trace()
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_FREEZE_REFUSAL,))
    h.monkeypatch.setattr(repair, "sync_changelog", moving_changelog_sync([]))
    _publish_rescripts(h, module=repair)
    ok = GhReply(0, "{}", "")
    stale = GhReply(1, json.dumps({"reason": "commits_after_clean_round"}), "")
    h.set_cw("review converge config", _CLEAN)
    # Before create, before the first arm, then the re-fence at the moved head.
    h.set_cw("review converge verify-tip", [ok, ok, stale])

    result, payload = _run_handing(h)

    assert result.status == "review_pending_approval"
    assert len(_arm_calls(h)) == 1
    assert payload["pr_info"] == {
        "number": PR_NUMBER,
        "url": PR_URL,
        "base": "main",
        "auto_merge": False,
    }


def test_a_clean_freeze_sync_re_arms_once_without_a_push(
    harness: Callable[..., Harness],
) -> None:
    h = harness().turn().trace()
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_FREEZE_REFUSAL,))
    head = h.local_head()
    clean = ChangelogSync(SyncState.CLEAN, None, head, None, (), (), "")
    h.monkeypatch.setattr(repair, "sync_changelog", lambda *_a, **_k: clean)

    result = h.run()

    assert result.status == "shipped"
    assert RELEASE_CUT_SYNC_FRICTION not in result.friction_highlights
    assert len(_arm_calls(h)) == 2
    assert h.local_head() == head
    # The create path's two fences only: nothing moved, so no re-fence.
    assert h.order.count("run_approval_fence") == 2


def test_a_failed_freeze_sync_blocks_with_the_hint(
    harness: Callable[..., Harness],
) -> None:
    h = harness().turn()
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_FREEZE_REFUSAL,))
    refused = ChangelogSync(SyncState.REFUSED, None, None, "dirty", (), (), "dirty")
    h.monkeypatch.setattr(repair, "sync_changelog", lambda *_a, **_k: refused)

    result, payload = _run_handing(h)

    assert result.blocker is not None
    assert result.blocker.reason == AUTOMERGE_NOT_ARMED
    assert payload["pr_info"]["number"] == PR_NUMBER
    assert payload["pr_info"]["url"] == PR_URL
    assert result.blocker.details.startswith(
        f"{FREEZE_PREFIX} changelog-sync refused (dirty): dirty\n"
    )
    assert "cw worktree changelog-sync" in result.blocker.details
    assert len(_arm_calls(h)) == 1
    assert RELEASE_CUT_SYNC_FRICTION not in result.friction_highlights


def test_a_second_freeze_refusal_blocks_after_one_sync(
    harness: Callable[..., Harness],
) -> None:
    h = harness().turn()
    h.arm = stub_prep_pr_finalize(
        Path.home(), arm_refusals=(_FREEZE_REFUSAL, _FREEZE_REFUSAL)
    )
    calls: list[tuple[str, dict[str, Any]]] = []
    h.monkeypatch.setattr(repair, "sync_changelog", moving_changelog_sync(calls))
    _publish_rescripts(h, module=repair)

    result = h.run()

    assert result.blocker is not None
    assert result.blocker.reason == AUTOMERGE_NOT_ARMED
    assert len(calls) == 1
    assert len(_arm_calls(h)) == 2
    assert RELEASE_CUT_SYNC_FRICTION in result.friction_highlights


def test_a_conflicting_arm_refusal_is_union_synced_and_re_armed(
    harness: Callable[..., Harness],
) -> None:
    h = _based(harness, ROW_BASE)[0].turn()
    push_epic_base(h.worktree)
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_UNION_REFUSAL,))
    calls: list[tuple[str, dict[str, Any]]] = []
    h.monkeypatch.setattr(repair, "sync_changelog", moving_changelog_sync(calls))
    _publish_rescripts(h, module=repair)

    result = h.run()

    assert result.status == "shipped"
    assert CHANGELOG_UNION_FRICTION in result.friction_highlights
    assert calls[0][0] == ROW_BASE
    assert calls[0][1] == {"union_conflict": True, "default_branch": "main"}
    assert len(_arm_calls(h)) == 2


def test_a_failed_union_sync_blocks_with_the_hint(
    harness: Callable[..., Harness],
) -> None:
    h = _based(harness, ROW_BASE)[0].turn()
    push_epic_base(h.worktree)
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_UNION_REFUSAL,))
    conflict = ChangelogSync(SyncState.CONFLICT, None, None, None, ("A.md",), (), "")
    h.monkeypatch.setattr(repair, "sync_changelog", lambda *_a, **_k: conflict)

    result = h.run()

    assert result.blocker is not None
    assert result.blocker.reason == AUTOMERGE_NOT_ARMED
    assert result.blocker.details.startswith(
        f"{PR_CONFLICTING_PREFIX} changelog-sync conflict (-): "
    )
    assert len(_arm_calls(h)) == 1


def test_a_default_base_conflicting_refusal_is_not_synced(
    harness: Callable[..., Harness],
) -> None:
    h = harness().turn()
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_UNION_REFUSAL,))

    def _never(*_a: Any, **_k: Any) -> ChangelogSync:
        msg = "the default base must not be synced"
        raise AssertionError(msg)

    h.monkeypatch.setattr(repair, "sync_changelog", _never)

    result = h.run()

    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == AUTOMERGE_NOT_ARMED
    assert result.blocker.details == _refusal(_UNION_REFUSAL, "", {}).details
    # Only the hint names this flag; the stubbed gh_stderr does not.
    assert "--union-conflict" in result.blocker.details
    assert f"{PR_CONFLICTING_PREFIX} changelog-sync" not in result.blocker.details


def test_a_run_that_already_merged_for_a_conflict_does_not_union_sync_again(
    harness: Callable[..., Harness],
) -> None:
    # A non-default base: on the default base this would pass without the guard.
    h = _based(harness, ROW_BASE)[0].turn()
    push_epic_base(h.worktree)
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_UNION_REFUSAL,))
    h.monkeypatch.setattr(
        "cw.codex_finalize._ship.check_mergeability_repairing",
        lambda *_a, **_k: MergeabilityOutcome(None, [], h.head),
    )
    calls: list[tuple[str, dict[str, Any]]] = []
    h.monkeypatch.setattr(repair, "sync_changelog", moving_changelog_sync(calls))

    result = h.run()

    assert result.blocker is not None
    assert result.blocker.reason == AUTOMERGE_NOT_ARMED
    assert "repair not attempted" not in result.blocker.details
    assert len(_arm_calls(h)) == 1
    assert calls == []


def test_each_repair_runs_once_in_one_run(
    harness: Callable[..., Harness],
) -> None:
    h = _based(harness, ROW_BASE)[0].turn()
    push_epic_base(h.worktree)
    h.arm = stub_prep_pr_finalize(
        Path.home(), arm_refusals=(_FREEZE_REFUSAL, _UNION_REFUSAL)
    )
    calls: list[tuple[str, dict[str, Any]]] = []
    h.monkeypatch.setattr(repair, "sync_changelog", moving_changelog_sync(calls))
    _publish_rescripts(h, module=repair)

    result = h.run()

    assert result.status == "shipped"
    assert len(calls) == 2
    assert len(_arm_calls(h)) == 3
    assert RELEASE_CUT_SYNC_FRICTION in result.friction_highlights
    assert CHANGELOG_UNION_FRICTION in result.friction_highlights


def test_a_re_fence_park_stops_before_the_re_arm(
    harness: Callable[..., Harness],
) -> None:
    h = harness(plan=LARGE_PLAN).turn().trace()
    recorded = GhReply(0, "REVIEW_APPROVAL_RECORDED\n", "")
    h.set_cw("review check-approval", [recorded, recorded, _PARK_MISSING])
    h.arm = stub_prep_pr_finalize(Path.home(), arm_refusals=(_FREEZE_REFUSAL,))
    calls: list[tuple[str, dict[str, Any]]] = []
    h.monkeypatch.setattr(repair, "sync_changelog", moving_changelog_sync(calls))
    _publish_rescripts(h, module=repair)

    result = h.run()

    assert result.status == "review_pending_approval"
    assert len(_arm_calls(h)) == 1
    assert h.origin_tip() == h.local_head()
