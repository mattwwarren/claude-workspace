"""Proof that a merged blocker cleared a scope drift park, on real git (#4042).

The adopted head is fixed, its signed plan names one file and it sits on a
dependency branch that adds six. The real scope gate script, installed in the
test HOME, gives every verdict.
"""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, TypedDict, Unpack

import pytest

from cw.dev_queue.scope_obsolescence import (
    demonstrate_obsolete_blocker,
    fork_and_touched,
)
from cw.dev_queue.scope_recovery_state import ScopeRecoveryNotAppliedError
from cw.merge_probe import GitFailedError
from cw.stage_verification.impl_gates import measure_installed_scope
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.scope_park_builders import (
    RECOVERY_BRANCH,
    RECOVERY_FENCE,
    RECOVERY_PLAN,
    RECOVERY_SLUG,
    RECOVERY_UPSTREAM,
    build_recovery_park,
    merged_pr_view,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from cw.dev_queue.scope_obsolescence import ScopeMeter
    from cw.models.scope_recovery import ScopeMeasurement, ScopeRetryProof
    from tests._shared.scope_park_builders import RecoveryPark, RecoveryParkOptions

_SECOND = ("src/second_0.py", "src/second_1.py", "src/second_2.py")


class _ProveOptions(TypedDict, total=False):
    """The keyword options of :func:`_prove`."""

    repo: str
    meter: ScopeMeter


@pytest.fixture
def make_park(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., RecoveryPark]:
    def _make(**kwargs: Unpack[RecoveryParkOptions]) -> RecoveryPark:
        return build_recovery_park(tmp_path, make_git_repo, monkeypatch, **kwargs)

    return _make


def _prove(
    park: RecoveryPark,
    *,
    repo: str = RECOVERY_SLUG,
    meter: ScopeMeter = measure_installed_scope,
) -> ScopeRetryProof:
    return demonstrate_obsolete_blocker(
        park.row(), park.snapshot(), repo_dir=park.repo, repo=repo, meter=meter
    )


def _refusal(park: RecoveryPark, **kwargs: Unpack[_ProveOptions]) -> str:
    with pytest.raises(ScopeRecoveryNotAppliedError) as caught:
        _prove(park, **kwargs)
    return caught.value.reason


def _gate(park: RecoveryPark, base: str) -> tuple[int, bool]:
    """``(touched paths, triggered)`` for the pinned head against *base*."""
    _fork, touched = fork_and_touched(park.repo, base, park.head)
    verdict = measure_installed_scope(RECOVERY_PLAN, touched, worktree=park.worktree)
    assert verdict is not None
    return len(touched), verdict.triggered


class TestMergeBaseSemantics:
    def test_unmerged_dependency_leaves_seven_paths_and_drift(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()

        assert _gate(park, park.base) == (7, True)

    def test_a_real_merge_moves_the_fork_to_the_dependency(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        tip = park.land()

        assert _gate(park, tip) == (1, False)
        assert fork_and_touched(park.repo, tip, park.head)[0] == park.dep_head

    def test_a_squash_leaves_the_fork_and_the_drift(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        tip = park.land(squash=True)

        assert _gate(park, tip) == (7, True)
        assert fork_and_touched(park.repo, tip, park.head)[0] == park.base

    def test_unknown_base_is_unreadable(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()

        with pytest.raises(GitFailedError, match="merge-base"):
            fork_and_touched(park.repo, "0" * 40, park.head)

    def test_a_failed_diff_is_unreadable(
        self, make_park: Callable[..., RecoveryPark], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        park = make_park()
        replies = iter(
            [
                subprocess.CompletedProcess([], 0, f"{park.base}\n", ""),
                subprocess.CompletedProcess([], 128, "", "fatal: bad object"),
            ]
        )
        monkeypatch.setattr(
            "cw.dev_queue.scope_obsolescence.git_bounded",
            lambda *_a: next(replies),
        )

        with pytest.raises(GitFailedError, match="git diff exited 128"):
            fork_and_touched(park.repo, park.base, park.head)


class TestProof:
    def test_merged_blocker_that_cleared_the_park(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        tip = park.merge_blocker()

        proof = _prove(park)

        assert proof.blocker_repo == RECOVERY_SLUG
        assert proof.blocker_pr == 8
        assert proof.base_branch == "main"
        assert proof.bound_base_oid == park.base
        assert proof.proof_base_oid == tip
        assert proof.bound_fork_oid == park.base
        assert proof.proof_fork_oid == park.dep_head
        assert proof.blocker_head_oid == park.dep_head
        assert proof.merge_commit == tip
        assert proof.proof_extra_files == []
        signature = park.row().plan_signature
        assert signature is not None
        assert proof.plan_fingerprint == signature.plan_fingerprint
        assert proof.scope_policy == signature.scope_policy
        assert proof.review_policy == signature.review_policy

    def test_squash_merge_still_exceeds_scope(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker(squash=True)

        assert _refusal(park) == "scope_still_exceeded"

    def test_residual_extras_within_the_allowance_pass(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park(own_extras=["src/own_0.py", "src/own_1.py"])
        park.bind()
        park.merge_blocker()

        assert _prove(park).proof_extra_files == ["src/own_0.py", "src/own_1.py"]

    def test_blocker_plus_six_own_extras_still_exceeds(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park(own_extras=[f"src/own_{n}.py" for n in range(6)])
        park.bind()
        park.merge_blocker()

        assert _refusal(park) == "scope_still_exceeded"

    def test_a_second_upstream_makes_the_blocker_not_sole(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park(second_upstream=_SECOND)
        park.bind()
        tip = park.land(branch="dep/second")
        park.script_blocker(
            merged_pr_view(
                merge_commit=tip, head=park.dep_head, files=RECOVERY_UPSTREAM
            )
        )

        assert _refusal(park) == "blocker_not_sole"

    @pytest.mark.parametrize(
        "files", [RECOVERY_UPSTREAM[:3], ()], ids=["partial", "no-files"]
    )
    def test_partial_coverage_is_not_sole(
        self, make_park: Callable[..., RecoveryPark], files: Sequence[str]
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker(files=files)

        assert _refusal(park) == "blocker_not_sole"

    def test_a_blocker_file_the_head_still_changes_is_not_sole(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        git_in(park.repo, "worktree", "remove", "--force", str(park.worktree))
        git_in(park.repo, "checkout", "-q", RECOVERY_BRANCH)
        commit_tracked_file(park.repo, RECOVERY_UPSTREAM[0], "changed again\n")
        head = git_in(park.repo, "rev-parse", "HEAD")
        git_in(park.repo, "checkout", "-q", "main")
        git_in(park.repo, "worktree", "add", "-q", str(park.worktree), RECOVERY_BRANCH)
        plan = park.worktree / ".cw" / "plan.md"
        plan.parent.mkdir()
        plan.write_text(RECOVERY_PLAN, encoding="utf-8")
        park.head = head
        park.edit_row(adopted_head_sha=head)
        park.script_adopted_pr()
        park.bind()
        park.merge_blocker()

        assert _refusal(park) == "blocker_not_sole"

    def test_a_fork_outside_the_blocker_history_is_not_sole(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        tip = park.land()
        park.script_blocker(
            merged_pr_view(merge_commit=tip, head=park.base, files=RECOVERY_UPSTREAM)
        )

        assert _refusal(park) == "blocker_not_sole"

    def test_a_park_the_head_does_not_reproduce(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        # A park over uncommitted turn files: the head never carried them.
        park = make_park(reported_extras=[*RECOVERY_UPSTREAM, "src/uncommitted.py"])
        park.bind()
        park.merge_blocker()

        assert _refusal(park) == "blocker_not_reproduced"

    def test_a_park_whose_bound_side_passes_is_not_reproduced(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        quiet = iter([(False, ()), (False, ())])

        def _meter(
            plan_text: str, touched: Sequence[str], *, worktree: Path
        ) -> ScopeMeasurement:
            assert plan_text == RECOVERY_PLAN
            real = measure_installed_scope(plan_text, touched, worktree=worktree)
            assert real is not None
            return real._replace(triggered=next(quiet)[0])

        assert _refusal(park, meter=_meter) == "blocker_not_reproduced"

    def test_an_unmeasurable_side_is_unverified(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()

        assert _refusal(park, meter=lambda *_a, **_kw: None) == "blocker_unverified"

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"state": "OPEN"}, "blocker_unmerged"),
            ({"state": "CLOSED"}, "blocker_unmerged"),
            ({"changedFiles": 11}, "blocker_unverified"),
            ({"baseRefName": "release"}, "blocker_unverified"),
            ({"mergeCommit": None}, "blocker_unverified"),
            ({"headRefOid": "abc123"}, "blocker_unverified"),
            ({"files": None}, "blocker_unverified"),
            ({"files": ["a"], "changedFiles": 1}, "blocker_unverified"),
        ],
        ids=[
            "unmerged",
            "closed",
            "truncated-list",
            "other-base",
            "no-merge-commit",
            "short-head",
            "no-files",
            "odd-file-entry",
        ],
    )
    def test_blocker_pr_reply_is_checked(
        self,
        make_park: Callable[..., RecoveryPark],
        overrides: dict[str, object],
        reason: str,
    ) -> None:
        park = make_park()
        park.bind()
        tip = park.land()
        park.script_blocker(
            merged_pr_view(
                merge_commit=tip,
                head=park.dep_head,
                files=RECOVERY_UPSTREAM,
                overrides=overrides,
            )
        )

        assert _refusal(park) == reason

    def test_unreadable_blocker_pr(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.land()
        park.gh.reply(
            "pr",
            "view",
            "https://github.com/example/widgets/pull/8",
            returncode=1,
            stderr="HTTP 502",
        )

        assert _refusal(park) == "blocker_unverified"

    def test_undecodable_blocker_pr(
        self, make_park: Callable[..., RecoveryPark], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()

        broken = ("utf-8", b"\xff", 0, 1, "invalid start byte")

        def _undecodable(*_a: object, **_kw: object) -> None:
            raise UnicodeDecodeError(*broken)

        monkeypatch.setattr(
            "cw.dev_queue.scope_obsolescence.fetch_pr_view", _undecodable
        )

        assert _refusal(park) == "blocker_unverified"

    def test_unreadable_origin_base(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        park.script_base("not-a-commit")

        assert _refusal(park) == "blocker_unverified"

    def test_merge_missing_from_the_fresh_base(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        park.script_base(park.base)

        assert _refusal(park) == "blocker_unverified"

    def test_merge_already_in_the_bound_base(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.base = park.merge_blocker()
        park.bind()

        assert _refusal(park) == "blocker_unverified"

    def test_a_timed_out_git_read(
        self, make_park: Callable[..., RecoveryPark], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()
        snapshot, task = park.snapshot(), park.row()

        def _timeout(argv: list[str], **_kw: object) -> None:
            raise subprocess.TimeoutExpired(argv, 10)

        monkeypatch.setattr("cw.merge_probe.run_git", _timeout)

        with pytest.raises(ScopeRecoveryNotAppliedError) as caught:
            demonstrate_obsolete_blocker(
                task,
                snapshot,
                repo_dir=park.repo,
                repo=RECOVERY_SLUG,
                meter=measure_installed_scope,
            )

        assert caught.value.reason == "blocker_unverified"
        assert isinstance(caught.value.__cause__, GitFailedError)

    def test_a_binding_from_another_repository(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()
        park.bind()
        park.merge_blocker()

        assert _refusal(park, repo="example/other") == "blocker_unverified"

    def test_a_snapshot_with_no_open_retry(
        self, make_park: Callable[..., RecoveryPark]
    ) -> None:
        park = make_park()

        assert park.snapshot().bound is None
        assert _refusal(park) == "blocker_unverified"
        assert RECOVERY_FENCE not in park.extras
