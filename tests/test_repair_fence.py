"""Tests for the repair recipe's review-approval and tip fence (#2771).

Real temp git repos. The Step 4.0 approval matrix lives once in
``test_review_approval.py`` (#2773); what stays here is the repair-level wiring
(``evaluate_repair_fence`` hands the row's approval fields and ``new_sha`` to
the shared predicate), the clean-mode Step 4.0b check, which loads a ledger
built with the real convergence engine, and the clean-sha remap carry (#2921):
the fence applies a remap in memory only and refuses one whose source is not
the clean sha.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cw.large_tier_release import row_attestation
from cw.models import (
    ClientConfig,
    QueueItemStatus,
    TicketTask,
    resolve_feature_branch,
)
from cw.models.client import ReviewConfig
from cw.models.orchestrator_config.lane import LaneConfig
from cw.reconcile.review_recipes.repair_fence import (
    FenceSnapshot,
    build_fence_snapshot,
    evaluate_repair_fence,
)
from cw.review_approval import (
    APPROVAL_ATTESTED,
    APPROVAL_MISSING,
    APPROVAL_NOT_REQUIRED,
    APPROVAL_RECORDED,
    APPROVAL_STALE,
)
from cw.review_convergence import load_ledger
from cw.worktree import worktree_path_for
from tests._review_approval_helpers import (
    ApprovalRepo,
    advance_main,
    head,
    make_approval_repo,
)
from tests._review_attestation_helpers import attestation_for
from tests._review_convergence_helpers import (
    REMAP_NEW_SHA,
    REMAP_OLD_SHA,
    TICKET_ID,
    clean_sha_remap,
    confirmed_ledger,
    fresh_ledger,
    write_ledger,
)
from tests._shared.git_repos import git_in
from tests.test_reconcile_gate_recipes import _client_with_lanes, _make_task

pytestmark = pytest.mark.release_cut


def _snapshot(**fields: object) -> FenceSnapshot:
    base = FenceSnapshot(
        ticket_id=TICKET_ID,
        tier="large",
        review_approver_kind="operator",
        review_approved_sha=None,
        clean_mode=False,
        ledger_path=None,
        base_branch="main",
    )
    return base._replace(**fields)


@pytest.fixture
def repo(make_git_repo_with_origin: Callable[..., tuple[Path, Path]]) -> ApprovalRepo:
    return make_approval_repo(make_git_repo_with_origin, "fence-repo")


def test_build_fence_snapshot_reads_the_row(tmp_path: Path) -> None:
    task = _make_task(
        status=QueueItemStatus.COMPLETED,
        computed_scope_tier="large",
        review_approver_kind="recipe",
        review_approved_sha="abc1234",
        worktree_path=tmp_path,
    )
    client = _client_with_lanes()

    snapshot = build_fence_snapshot(task, client)

    assert snapshot.tier == "large"
    assert snapshot.review_approver_kind == "recipe"
    assert snapshot.review_approved_sha == "abc1234"
    assert snapshot.clean_mode is False
    assert snapshot.ledger_path == tmp_path / ".cw" / "review-convergence.json"
    assert snapshot.derived_checkout is None
    assert snapshot.base_branch == "main"


@pytest.mark.parametrize(
    ("review", "expected"),
    [
        pytest.param(ReviewConfig(convergence="clean"), True, id="default"),
        pytest.param(
            ReviewConfig(convergence="clean", default_merge_tolerance=False),
            False,
            id="strict-opt-out",
        ),
    ],
)
def test_build_fence_snapshot_carries_the_strict_tolerance_opt_out(
    review: ReviewConfig, expected: bool
) -> None:
    client = _client_with_lanes().model_copy(update={"review": review})

    snapshot = build_fence_snapshot(_make_task(), client)

    assert snapshot.default_merge_tolerance is expected


def test_build_fence_snapshot_without_worktree(tmp_path: Path) -> None:
    client = _client_with_lanes().model_copy(
        update={"workspace_path": tmp_path / "ws", "worktree_base": tmp_path / "wt"}
    )

    snapshot = build_fence_snapshot(_make_task(worktree_path=None), client)

    assert snapshot.ledger_path is None
    assert snapshot.derived_checkout is None


# --- Step 4.0 wiring ----------------------------------------------------------


def test_small_tier_passes_outside_clean_mode(repo: ApprovalRepo) -> None:
    verdict = evaluate_repair_fence(
        _snapshot(tier="small"),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=None,
    )

    assert verdict.passed is True
    assert verdict.approval_token == APPROVAL_NOT_REQUIRED
    assert verdict.tip_reason is None


def test_large_with_approval_at_head_passes(repo: ApprovalRepo) -> None:
    verdict = evaluate_repair_fence(
        _snapshot(review_approved_sha=repo.approved[:12]),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=None,
    )

    assert verdict.passed is True
    assert verdict.approval_token == APPROVAL_RECORDED


def test_history_rewrite_fails_large_tier_ancestry(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    advance_main(repo.origin, repo.worktree, tmp_path / "side", "main_only.py")
    git_in(repo.worktree, "rebase", "origin/main")

    verdict = evaluate_repair_fence(
        _snapshot(review_approved_sha=repo.approved),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=None,
    )

    assert verdict.passed is False
    assert verdict.approval_token == APPROVAL_STALE


# --- large_tier_release (#4209) ----------------------------------------------

_ENGINE = "code-review"


def _release_client(tmp_path: Path, lane_release: str | None) -> ClientConfig:
    return ClientConfig.model_validate(
        {
            "name": "acme",
            "workspace_path": tmp_path,
            "default_branch": "main",
            "review": ReviewConfig.model_validate(
                {"convergence": "clean", "engine": {"skill": _ENGINE}}
            ),
            "lanes": [LaneConfig(name="default", large_tier_release=lane_release)],
        }
    )


def _attested_task(repo: ApprovalRepo, **att_fields: object) -> TicketTask:
    fields: dict[str, object] = {
        "engine": _ENGINE,
        "written_at": datetime.now(UTC),
        "ticket_id": TICKET_ID,
        "client": "acme",
    }
    fields.update(att_fields)
    return _make_task(
        ticket_id=TICKET_ID,
        scope_hint="large",
        lane="default",
        worktree_path=repo.worktree,
        review_attestation=attestation_for(repo.approved, **fields),
    )


def _release_verdict(
    repo: ApprovalRepo, tmp_path: Path, lane_release: str | None, **att_fields: object
) -> tuple[FenceSnapshot, str]:
    client = _release_client(tmp_path, lane_release)
    snapshot = build_fence_snapshot(_attested_task(repo, **att_fields), client)
    verdict = evaluate_repair_fence(
        snapshot._replace(clean_mode=False),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=None,
    )
    return snapshot, verdict.approval_token


def test_snapshot_carries_the_lanes_release_mode(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    default, _ = _release_verdict(repo, tmp_path, None)
    attest, _ = _release_verdict(repo, tmp_path, "attestation")
    off, _ = _release_verdict(repo, tmp_path, "off")

    assert default.large_tier_release == "approval"
    assert attest.large_tier_release == "attestation"
    assert off.large_tier_release == "off"
    assert attest.attestation is not None
    assert attest.attestation.attestation is not None


def test_snapshot_without_an_explicit_release_defaults_to_approval(
    repo: ApprovalRepo,
) -> None:
    assert _snapshot().large_tier_release == "approval"
    assert _snapshot().attestation is None


def test_attestation_lane_passes_an_unapproved_large_head(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    _, token = _release_verdict(repo, tmp_path, "attestation")
    assert token == APPROVAL_ATTESTED


def test_default_lane_still_parks_the_same_attested_head(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    _, token = _release_verdict(repo, tmp_path, None)
    assert token == APPROVAL_MISSING


def test_attestation_lane_parks_when_a_condition_fails(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    _, null_engine = _release_verdict(repo, tmp_path, "attestation", engine=None)
    _, failed = _release_verdict(repo, tmp_path, "attestation", verdict="FAIL")

    assert null_engine == APPROVAL_MISSING
    assert failed == APPROVAL_MISSING


def test_attestation_lane_parks_a_head_past_the_attested_one(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    client = _release_client(tmp_path, "attestation")
    snapshot = build_fence_snapshot(_attested_task(repo), client)
    git_in(repo.worktree, "commit", "--allow-empty", "-m", "rewritten history")

    verdict = evaluate_repair_fence(
        snapshot._replace(clean_mode=False),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=None,
    )

    assert verdict.passed is False
    assert verdict.approval_token == APPROVAL_MISSING
    assert "untolerated_commit" in verdict.detail


def test_off_lane_passes_a_large_head_with_no_approval(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    _, token = _release_verdict(repo, tmp_path, "off")
    assert token == APPROVAL_NOT_REQUIRED


def test_the_attestation_inputs_are_copied_off_the_row_with_no_subprocess(
    repo: ApprovalRepo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    def _forbidden(*_a: object, **_kw: object) -> object:
        msg = "the snapshot must run no subprocess"
        raise AssertionError(msg)

    monkeypatch.setattr(subprocess, "run", _forbidden)
    monkeypatch.setattr(subprocess, "Popen", _forbidden)
    client = _release_client(tmp_path, "attestation")
    task = _attested_task(repo)

    snapshot = build_fence_snapshot(task, client)

    assert snapshot.attestation == row_attestation(
        task, client, worktree=repo.worktree, base_branch="main"
    )


# --- Step 4.0b (clean mode) -------------------------------------------------


def test_clean_mode_without_ledger_is_stale(repo: ApprovalRepo, tmp_path: Path) -> None:
    verdict = evaluate_repair_fence(
        _snapshot(
            tier="small",
            clean_mode=True,
            ledger_path=tmp_path / "missing.json",
        ),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.passed is False
    assert verdict.approval_token == APPROVAL_NOT_REQUIRED
    assert verdict.tip_reason == "no_clean_round"


def test_clean_mode_with_no_worktree_is_stale(repo: ApprovalRepo) -> None:
    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=None),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.tip_reason == "no_clean_round"


def test_clean_mode_foreign_ledger_is_stale(repo: ApprovalRepo, tmp_path: Path) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=head(repo.worktree)))

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path, ticket_id="T-9"),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.passed is False
    assert verdict.tip_reason == "no_clean_round"


def test_clean_mode_corrupt_ledger_is_stale(repo: ApprovalRepo, tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    path.write_text("{not json", encoding="utf-8")

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.tip_reason == "no_clean_round"


def test_clean_mode_in_progress_ledger_is_stale(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    path = write_ledger(tmp_path, fresh_ledger())

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.tip_reason == "no_clean_round"


def test_clean_mode_origin_tip_mismatch_is_stale(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=head(repo.worktree)))

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip="f" * 40,
    )

    assert verdict.tip_reason == "head_not_origin_tip"


def test_clean_mode_unreadable_origin_tip_is_fetch_failed(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=head(repo.worktree)))

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=None,
    )

    assert verdict.passed is False
    # #2910: an unreadable origin tip is a fetch failure, not a stale head.
    assert verdict.tip_reason == "tip_check_fetch_failed"
    assert verdict.detail == (
        "small tier: no review approval needed; origin's branch tip could not be read "
        "(ls-remote failed, timed out or returned no ref)"
    )


def test_clean_mode_converged_at_new_head_passes(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=head(repo.worktree)))

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.passed is True
    assert verdict.tip_reason is None


def test_history_rewrite_fails_clean_mode_tip(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    """The #2815 tolerance is NOT extended to a rewritten head."""
    path = write_ledger(tmp_path, confirmed_ledger(sha=head(repo.worktree)))
    advance_main(repo.origin, repo.worktree, tmp_path / "side", "main_only.py")
    git_in(repo.worktree, "rebase", "origin/main")

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.passed is False
    assert verdict.tip_reason == "commits_after_clean_round"


# --- the carry's refusal reason (#3375) ---------------------------------------


def test_clean_mode_remap_refusal_is_named_in_the_detail(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha="old-head"))

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
        remap=None,
        remap_refusal="the new head differs from the merge on: ['x.py']",
    )

    assert verdict.passed is False
    assert (
        "; ledger remap skipped: the new head differs from the merge on: ['x.py']"
        in verdict.detail
    )


def test_no_refusal_keeps_the_detail_unchanged(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha="old-head"))

    verdict = evaluate_repair_fence(
        _snapshot(tier="small", clean_mode=True, ledger_path=path),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.passed is False
    assert "remap skipped" not in verdict.detail


def _remap_snapshot(ledger_path: Path | None, **fields: object) -> FenceSnapshot:
    base = FenceSnapshot(
        ticket_id=TICKET_ID,
        tier="small",
        review_approver_kind=None,
        review_approved_sha=None,
        clean_mode=True,
        ledger_path=ledger_path,
        base_branch="main",
    )
    return base._replace(**fields)


# --- fence (in memory) -------------------------------------------------------


def test_fence_applies_the_remap_in_memory_only(tmp_path: Path) -> None:
    before = confirmed_ledger(sha=REMAP_OLD_SHA)
    path = write_ledger(tmp_path, before)

    verdict = evaluate_repair_fence(
        _remap_snapshot(path),
        repo=tmp_path,
        new_sha=REMAP_NEW_SHA,
        origin_tip=REMAP_NEW_SHA,
        remap=clean_sha_remap(),
    )

    assert verdict.passed is True
    assert verdict.remapped is not None
    assert verdict.remapped.last_clean_sha == REMAP_NEW_SHA
    assert verdict.pre_image == before
    assert load_ledger(path) == before


def test_fence_refuses_a_remap_whose_source_is_not_the_clean_sha(
    tmp_path: Path,
) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha="tolerated-past"))

    verdict = evaluate_repair_fence(
        _remap_snapshot(path),
        repo=tmp_path,
        new_sha=REMAP_NEW_SHA,
        origin_tip=REMAP_NEW_SHA,
        remap=clean_sha_remap(),
    )

    assert verdict.passed is False
    assert verdict.tip_reason == "commits_after_clean_round"
    assert verdict.remapped is None
    assert "ledger remap refused" in verdict.detail


def test_fence_ignores_the_remap_outside_clean_mode(tmp_path: Path) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=REMAP_OLD_SHA))

    verdict = evaluate_repair_fence(
        _remap_snapshot(path, clean_mode=False),
        repo=tmp_path,
        new_sha=REMAP_NEW_SHA,
        origin_tip=REMAP_NEW_SHA,
        remap=clean_sha_remap(),
    )

    assert verdict.passed is True
    assert verdict.remapped is None


def test_failed_approval_does_not_carry_the_remap(tmp_path: Path) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=REMAP_OLD_SHA))

    verdict = evaluate_repair_fence(
        _remap_snapshot(path, tier="large", review_approver_kind=None),
        repo=tmp_path,
        new_sha=REMAP_NEW_SHA,
        origin_tip=REMAP_NEW_SHA,
        remap=clean_sha_remap(),
    )

    assert verdict.passed is False
    assert verdict.remapped is None
    assert verdict.pre_image is None


def test_remap_that_still_fails_the_tip_is_not_carried(tmp_path: Path) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=REMAP_OLD_SHA))

    verdict = evaluate_repair_fence(
        _remap_snapshot(path),
        repo=tmp_path,
        new_sha="other-head",
        origin_tip="other-head",
        remap=clean_sha_remap(),
    )

    assert verdict.passed is False
    assert verdict.remapped is None


# --- Derived (unstamped) worktree, #4040 --------------------------------------


@pytest.mark.parametrize(
    "recorded_branch",
    [
        pytest.param(None, id="default-branch"),
        pytest.param("custom/recorded", id="recorded"),
    ],
)
def test_unstamped_row_derives_its_worktree_and_checkout(
    tmp_path: Path, recorded_branch: str | None
) -> None:
    client = _client_with_lanes().model_copy(
        update={"workspace_path": tmp_path / "ws", "worktree_base": tmp_path / "wt"}
    )
    task = _make_task(ticket_id=TICKET_ID, worktree_path=None, branch=recorded_branch)
    branch = resolve_feature_branch(TICKET_ID, client, task)
    worktree = worktree_path_for(client, branch)
    worktree.mkdir(parents=True)

    snapshot = build_fence_snapshot(task, client)

    assert snapshot.ledger_path == worktree / ".cw" / "review-convergence.json"
    assert snapshot.derived_checkout == (worktree, branch)


def test_build_fence_snapshot_launches_no_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client_with_lanes().model_copy(
        update={"workspace_path": tmp_path / "ws", "worktree_base": tmp_path / "wt"}
    )
    task = _make_task(ticket_id=TICKET_ID, worktree_path=None)
    branch = resolve_feature_branch(TICKET_ID, client, task)
    worktree_path_for(client, branch).mkdir(parents=True)

    refusal = "build_fence_snapshot must not launch a subprocess"

    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError(refusal)

    monkeypatch.setattr("subprocess.Popen", _refuse)

    snapshot = build_fence_snapshot(task, client)

    assert snapshot.derived_checkout is not None


def test_clean_mode_derived_worktree_on_its_branch_passes(
    repo: ApprovalRepo, tmp_path: Path
) -> None:
    path = write_ledger(tmp_path, confirmed_ledger(sha=head(repo.worktree)))

    verdict = evaluate_repair_fence(
        _snapshot(
            tier="small",
            clean_mode=True,
            ledger_path=path,
            derived_checkout=(repo.worktree, "feature"),
        ),
        repo=repo.worktree,
        new_sha=head(repo.worktree),
        origin_tip=head(repo.worktree),
    )

    assert verdict.passed is True
    assert verdict.tip_reason is None


def _checkout_other_branch(worktree: Path) -> None:
    git_in(worktree, "checkout", "-b", "other")


def _detach_head(worktree: Path) -> None:
    git_in(worktree, "checkout", "--detach")


@pytest.mark.parametrize(
    ("prepare", "derived_name"),
    [
        pytest.param(_checkout_other_branch, "repo", id="other-branch"),
        pytest.param(_detach_head, "repo", id="detached-head"),
        pytest.param(lambda _wt: None, "plain-dir", id="not-a-repository"),
    ],
)
def test_clean_mode_derived_worktree_off_its_branch_is_refused(
    repo: ApprovalRepo,
    tmp_path: Path,
    prepare: Callable[[Path], None],
    derived_name: str,
) -> None:
    prepare(repo.worktree)
    derived = repo.worktree if derived_name == "repo" else tmp_path / "plain-dir"
    derived.mkdir(exist_ok=True)
    path = write_ledger(tmp_path, confirmed_ledger(sha=repo.approved))

    verdict = evaluate_repair_fence(
        _snapshot(
            tier="small",
            clean_mode=True,
            ledger_path=path,
            derived_checkout=(derived, "feature"),
        ),
        repo=repo.worktree,
        new_sha=repo.approved,
        origin_tip=repo.approved,
    )

    assert verdict.passed is False
    assert verdict.tip_reason == "no_clean_round"
    assert "is not checked out on 'feature'" in verdict.detail
