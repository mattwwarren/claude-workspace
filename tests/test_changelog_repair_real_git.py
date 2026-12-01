"""Real-git tests for the repair_changelog_conflict recipe (#2771).

Temp repos and real git throughout; only gh (``FakeGhHead``) and the arm
script (``FakeArmScript``) are faked. The history is the release-moved case:
main renamed ``[Unreleased]`` to ``1.1.0`` after the branch forked, and
``.gitattributes`` puts CHANGELOG.md on the ``union`` merge driver.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cw._git import run_git
from cw.dev_queue import dev_queue_lock, load_dev_queue, save_dev_queue
from cw.dispatch import apply_staged_decision
from cw.dispatch.claim.claimed_row import _stamp_spawn_success
from cw.models import (
    ClientConfig,
    DevQueueStore,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    TicketTask,
    resolve_feature_branch,
)
from cw.models.client import ReviewConfig
from cw.reconcile.review_recipes import _shared, changelog_repair, repair_engine
from cw.reconcile.review_recipes import repair_git as git_mod
from cw.reconcile.review_recipes.repair_engine import dispatch_repair
from cw.reconcile.review_recipes.repair_git import _conflict_set
from cw.repair_disposition import RepairDisposition as D
from cw.review_convergence import LEDGER_RELATIVE_PATH, evaluate_tip, load_ledger
from cw.worktree import worktree_path_for
from tests import _git_sandbox
from tests._changelog_cut_helpers import (
    BRANCH,
    CL_BASE,
    CL_EXPECTED,
    CL_MAIN,
    CL_MAIN_SIBLING,
    TICKET,
    ReleaseMovedRepo,
    build_release_moved_repo,
)
from tests._changelog_repair_helpers import (
    DEFAULT_REF,
    NEW_SHA,
    PR_URL,
    FakeArmScript,
    FakeGhHead,
    LogEntry,
    assert_no_scratch_left,
    failing_hooks,
    make_client,
    make_repair_job,
    origin_bytes,
    origin_file,
    origin_tip,
    payloads,
    repair_task,
    scratch_path,
)
from tests._review_convergence_helpers import confirmed_ledger, write_ledger
from tests._shared.git_repos import git_in, push_commit_to_origin
from tests.test_reconcile_gate_recipes import _make_task

pytestmark = pytest.mark.release_cut

_REPO_ROOT = Path(__file__).resolve().parent.parent
_REAL_GATE = _REPO_ROOT / ".claude" / "scripts" / "check_changelog_frozen.py"
_REAL_ARM_SCRIPT = _REPO_ROOT / ".claude" / "scripts" / "prep_pr_finalize.py"
_FREEZE_PYPROJECT = (
    '[project]\nname = "x"\nversion = "1.1.0"\n\n'
    '[tool.cw.changelog_freeze]\nsince_tag = "v1.0.0"\n'
)
_REPAIR_IDENTITY = "cw-changelog-repair|cw-changelog-repair@users.noreply.invalid"


@pytest.fixture
def scenario(tmp_path: Path, make_git_repo: Callable[..., Path]) -> ReleaseMovedRepo:
    return build_release_moved_repo(tmp_path, make_git_repo)


def test_baseline_union_rebase_silently_corrupts(
    scenario: ReleaseMovedRepo, tmp_path: Path
) -> None:
    """Documents the premise: a plain rebase reports no conflict at all.

    ``git_in`` raises on a non-zero exit, so reaching the assertions proves the
    rebase finished without stopping on CHANGELOG.md.
    """
    side = tmp_path / "side"
    _git_sandbox.run("clone", "-q", str(scenario.origin), str(side), text=False)
    git_in(side, "checkout", "-q", BRANCH)
    git_in(side, "-c", "user.name=t", "-c", "user.email=t@t", "rebase", "origin/main")
    assert git_in(side, "status", "--porcelain", "--untracked-files=no") == ""

    # Only the stable premise: the rebase exits 0 (no conflict stop) and its
    # result is not the text a structural rebuild produces. Where git's union
    # driver files the bullet depends on its diff alignment, which varies by
    # git version, so it is deliberately not asserted.
    assert (side / "CHANGELOG.md").read_text(encoding="utf-8") != CL_EXPECTED


def test_detector_under_merge_union(scenario: ReleaseMovedRepo) -> None:
    """R1: merge-tree alone sees no conflict; the both-sides check adds it."""
    git_in(scenario.clone, "fetch", "origin")
    merged = run_git(
        [
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            DEFAULT_REF,
            scenario.branch_sha,
        ],
        cwd=scenario.clone,
        capture_output=True,
    )

    assert merged.returncode == 0
    assert len(merged.stdout.split()) == 1
    conflict_set, merge_base = _conflict_set(
        scenario.clone, DEFAULT_REF, scenario.branch_sha
    )
    assert conflict_set == frozenset({"CHANGELOG.md"})
    assert merge_base == scenario.base_sha


def _arm_proves_push(
    monkeypatch: pytest.MonkeyPatch, scenario: ReleaseMovedRepo
) -> list[str]:
    """At the moment PR_ACTION_TAKEN is recorded, origin already has the push."""
    tips: list[str] = []
    real = _shared.record_event

    def _hook(event_type: OrchestratorEventType, payload: Any, **kw: Any) -> object:
        if event_type == OrchestratorEventType.PR_ACTION_TAKEN:
            tips.append(origin_tip(scenario))
        return real(event_type, payload, **kw)

    monkeypatch.setattr(_shared, "record_event", _hook)
    return tips


def test_real_repair_rebuilds_pushes_and_arms_small_tier(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    tips = _arm_proves_push(monkeypatch, scenario)
    client = make_client(scenario.clone)

    assert dispatch_repair(make_repair_job(client)) == TICKET

    assert origin_file(scenario, "CHANGELOG.md") == CL_EXPECTED
    assert origin_file(scenario, "src/app.py") == "def app():\n    return 2\n"
    assert origin_file(scenario, "src/other.py") == "OTHER = 2\n"
    new_tip = origin_tip(scenario)
    # The rebased branch commit, then the CHANGELOG rebuild commit, on main.
    assert git_in(scenario.origin, "rev-parse", f"{new_tip}~2") == scenario.main_sha
    (taken,) = payloads(OrchestratorEventType.PR_ACTION_TAKEN)
    assert taken["evidence_snapshot"]["expected_sha"] == scenario.branch_sha
    assert taken["evidence_snapshot"]["new_sha"] == new_tip
    assert tips == [new_tip]
    (argv,) = arm.calls()
    assert argv[-2:] == ["--head-sha", new_tip]
    assert payloads(OrchestratorEventType.PR_ACTION_FAILED) == []
    assert_no_scratch_left(scenario)


def _clean_task(scenario: ReleaseMovedRepo, worktree: Path, sha: str) -> Any:
    write_ledger(worktree, confirmed_ledger(sha=sha, ticket_id=TICKET))
    return repair_task(worktree_path=worktree)


def _row_as_completion_leaves_it(client: ClientConfig, worktree: Path) -> TicketTask:
    """A row taken through the real spawn stamp and ``shipped`` completion.

    ``worktree_path`` is never set by hand: what the row holds afterwards is
    what production leaves on it. ``pr_state`` is added last because hydration
    writes it later, not completion.
    """
    task = _make_task(
        ticket_id=TICKET,
        status=QueueItemStatus.RUNNING,
        stage=Stage.FINALIZE,
        session_id=None,
        computed_scope_tier="small",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stamp_spawn_success(
        task, client_name=client.name, session_id="sess-1", worktree_path=worktree
    )
    with dev_queue_lock():
        store = load_dev_queue()
        (row,) = store.tasks
        apply_staged_decision(
            row,
            "shipped",
            {"status": "shipped", "pr": {"url": PR_URL}},
            {client.name: client},
        )
        save_dev_queue(store)
    (completed,) = load_dev_queue().tasks
    completed.pr_state = repair_task().pr_state
    return completed


def _completed_row_with_derived_worktree(
    scenario: ReleaseMovedRepo, client: ClientConfig, *, detach: bool = False
) -> tuple[TicketTask, Path]:
    """A completed row never stamped with a worktree, and its derived tree.

    Dispatch never sets ``TicketTask.worktree_path`` (#4040), so the repair
    must find the ledger through the branch-derived path.
    """
    branch = resolve_feature_branch(TICKET, client)
    worktree = worktree_path_for(client, branch)
    git_in(
        scenario.clone,
        "worktree",
        "add",
        "-b",
        branch,
        str(worktree),
        scenario.branch_sha,
    )
    write_ledger(worktree, confirmed_ledger(sha=scenario.branch_sha, ticket_id=TICKET))
    if detach:
        git_in(worktree, "checkout", "--detach")
    task = _row_as_completion_leaves_it(client, worktree)
    assert task.status is QueueItemStatus.COMPLETED
    assert task.worktree_path is None
    return task, worktree


def test_real_clean_mode_repair_of_a_completed_row_reads_the_derived_ledger(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeGhHead([], oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    client = make_client(scenario.clone, review=ReviewConfig(convergence="clean"))
    task, worktree = _completed_row_with_derived_worktree(scenario, client)

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    new_tip = origin_tip(scenario)
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert ledger.last_clean_sha == new_tip
    (remap,) = ledger.clean_sha_remaps
    assert remap.to_sha == new_tip
    (argv,) = arm.calls()
    assert argv[-2:] == ["--head-sha", new_tip]
    assert payloads(OrchestratorEventType.SESSION_NEEDS_ATTENTION) == []
    assert payloads(OrchestratorEventType.PR_ACTION_FAILED) == []


def test_real_clean_mode_repair_refuses_a_derived_worktree_off_its_branch(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    FakeGhHead([], oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    client = make_client(scenario.clone, review=ReviewConfig(convergence="clean"))
    task, worktree = _completed_row_with_derived_worktree(scenario, client, detach=True)
    ledger_path = worktree / LEDGER_RELATIVE_PATH
    before = ledger_path.read_bytes()

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    assert arm.calls() == []
    assert ledger_path.read_bytes() == before
    (attention,) = payloads(OrchestratorEventType.SESSION_NEEDS_ATTENTION)
    assert attention["paused_status"] == "changelog_repair_unarmed"
    assert "is not checked out on" in json.dumps(attention)


def test_real_clean_mode_repair_remaps_the_ledger_and_arms(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeGhHead([], oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    worktree = tmp_path / "ticket-wt"
    task = _clean_task(scenario, worktree, scenario.branch_sha)
    client = make_client(scenario.clone, review=ReviewConfig(convergence="clean"))

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    new_tip = origin_tip(scenario)
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert ledger.last_clean_sha == new_tip
    (remap,) = ledger.clean_sha_remaps
    assert remap.from_sha == scenario.branch_sha
    assert remap.to_sha == new_tip
    assert remap.commits == 1
    (argv,) = arm.calls()
    assert argv[-2:] == ["--head-sha", new_tip]
    assert payloads(OrchestratorEventType.SESSION_NEEDS_ATTENTION) == []
    assert payloads(OrchestratorEventType.PR_ACTION_FAILED) == []


@pytest.mark.parametrize("union", [True, False], ids=["union", "no_union"])
def test_real_clean_mode_repair_carries_review_for_a_changelog_touching_commit(
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    union: bool,
) -> None:
    """#3375: a sibling's bullet at the same spot makes range-diff read ``!``/``<``."""
    scenario = build_release_moved_repo(
        tmp_path, make_git_repo, main_changelog=CL_MAIN_SIBLING, union=union
    )
    FakeGhHead([], oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    worktree = tmp_path / "ticket-wt"
    task = _clean_task(scenario, worktree, scenario.branch_sha)
    client = make_client(scenario.clone, review=ReviewConfig(convergence="clean"))

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    new_tip = origin_tip(scenario)
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert ledger.last_clean_sha == new_tip
    (remap,) = ledger.clean_sha_remaps
    assert remap.from_sha == scenario.branch_sha
    assert remap.to_sha == new_tip
    assert remap.commits == 1
    (argv,) = arm.calls()
    assert argv[-2:] == ["--head-sha", new_tip]
    assert payloads(OrchestratorEventType.SESSION_NEEDS_ATTENTION) == []
    assert payloads(OrchestratorEventType.PR_ACTION_FAILED) == []
    verdict = evaluate_tip(ledger, head_sha=new_tip, origin_tip_sha=new_tip)
    assert verdict.decision == "accepted"
    changelog = origin_file(scenario, "CHANGELOG.md")
    assert "- Delta fix (#4)." in changelog
    assert "- Gamma fix (#3)." in changelog


def test_real_clean_mode_repair_not_at_the_old_head_stays_unarmed(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeGhHead([], oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    worktree = tmp_path / "ticket-wt"
    task = _clean_task(scenario, worktree, scenario.main_sha)
    ledger_path = worktree / LEDGER_RELATIVE_PATH
    before = ledger_path.read_bytes()
    client = make_client(scenario.clone, review=ReviewConfig(convergence="clean"))

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    assert arm.calls() == []
    assert ledger_path.read_bytes() == before
    (attention,) = payloads(OrchestratorEventType.SESSION_NEEDS_ATTENTION)
    assert attention["paused_status"] == "changelog_repair_unarmed"
    assert attention["review_tip_check"] == "stale"


def test_real_repair_large_tier_ends_unarmed(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    client = make_client(scenario.clone)
    task = repair_task(
        computed_scope_tier="large",
        review_approver_kind="operator",
        review_approved_sha=scenario.branch_sha,
    )

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    assert arm.calls() == []
    (attention,) = payloads(OrchestratorEventType.SESSION_NEEDS_ATTENTION)
    assert attention["paused_status"] == "changelog_repair_unarmed"
    assert attention["review_approval_check"] == "stale"
    assert attention["new_sha"] == origin_tip(scenario)
    assert_no_scratch_left(scenario)


@pytest.mark.parametrize("tier", ["small", "large"])
def test_real_repair_of_an_armed_pr_disarms_before_the_push(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch, tier: str
) -> None:
    log: list[LogEntry] = []
    real = git_mod.run_git

    def _logged(argv: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        log.append(("git", *argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(git_mod, "run_git", _logged)
    gh_head = FakeGhHead(log, armed=True, oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    client = make_client(scenario.clone)
    task = repair_task(computed_scope_tier=tier)

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    push_at = next(i for i, e in enumerate(log) if "push" in e)
    assert log.index(("gh", "disarm")) < push_at
    assert gh_head.armed is False
    if tier == "large":
        assert arm.calls() == []
    else:
        (argv,) = arm.calls()
        assert argv[-2:] == ["--head-sha", origin_tip(scenario)]
    assert_no_scratch_left(scenario)


def test_real_lease_holds_against_a_concurrent_push(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)
    real = git_mod.run_git
    late: list[str] = []

    def _race(argv: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "push" in argv and not late:
            late.append(
                push_commit_to_origin(
                    scenario.origin, BRANCH, tmp_path / "racer", "late.txt"
                )
            )
        return real(argv, **kwargs)

    monkeypatch.setattr(git_mod, "run_git", _race)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) is None

    (failed,) = payloads(OrchestratorEventType.PR_ACTION_FAILED)
    assert failed["disposition"] == D.PUSH_REJECTED.value
    assert origin_tip(scenario) == late[0]
    assert git_in(scenario.origin, "rev-parse", f"{late[0]}^") == scenario.branch_sha
    assert payloads(OrchestratorEventType.PR_ACTION_TAKEN) == []
    assert_no_scratch_left(scenario)


def test_real_non_changelog_conflict_parks(
    tmp_path: Path, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = build_release_moved_repo(
        tmp_path,
        make_git_repo,
        main_code_file="src/app.py",
        main_code="def app():\n    return 3\n",
    )
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) is None

    (failed,) = payloads(OrchestratorEventType.PR_ACTION_FAILED)
    assert failed["disposition"] == D.NON_CHANGELOG_CONFLICT.value
    assert "src/app.py" in failed["error"]
    assert origin_tip(scenario) == scenario.branch_sha
    assert (
        changelog_repair._LATCH.attempts(("acme", TICKET, failed["pr_url"]))
        == repair_engine._MAX_ATTEMPTS
    )
    assert_no_scratch_left(scenario)


def _install_real_gate(scenario: ReleaseMovedRepo) -> None:
    """The repo's real freeze-gate script, in the client workspace."""
    target = scenario.clone / ".claude" / "scripts" / _REAL_GATE.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(_REAL_GATE, target)


def _frozen_scenario(
    tmp_path: Path, make_git_repo: Callable[..., Path], **kwargs: Any
) -> ReleaseMovedRepo:
    scenario = build_release_moved_repo(
        tmp_path,
        make_git_repo,
        tags=True,
        extra_base_files={"pyproject.toml": _FREEZE_PYPROJECT},
        **kwargs,
    )
    _install_real_gate(scenario)
    return scenario


def test_real_freeze_gate_passes_on_the_rebuilt_file(
    tmp_path: Path, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = _frozen_scenario(tmp_path, make_git_repo)
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) == TICKET

    assert origin_file(scenario, "CHANGELOG.md") == CL_EXPECTED
    assert payloads(OrchestratorEventType.PR_ACTION_FAILED) == []


def test_real_freeze_gate_violation_parks_as_gate_failed(
    tmp_path: Path, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main edited the released 1.0.0 section after its tag: the gate must say so."""
    scenario = _frozen_scenario(
        tmp_path,
        make_git_repo,
        main_changelog=CL_MAIN.replace("- Initial (#0).", "- Initial (#0), edited."),
    )
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) is None

    (failed,) = payloads(OrchestratorEventType.PR_ACTION_FAILED)
    assert failed["disposition"] == D.GATE_FAILED.value
    assert "section_changed" in failed["error"]
    assert origin_tip(scenario) == scenario.branch_sha
    assert_no_scratch_left(scenario)


def test_run_arm_argv_is_accepted_by_the_real_arm_parser(tmp_path: Path) -> None:
    repo = tmp_path / "armrepo"
    repo.mkdir()
    fake = FakeArmScript(repo)
    git_mod._run_arm(fake.path, 42, repo, NEW_SHA)
    (argv,) = fake.calls()
    spec = importlib.util.spec_from_file_location(
        "_real_prep_pr_finalize", _REAL_ARM_SCRIPT
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    args = module.build_parser().parse_args(argv)

    assert args.head_sha == NEW_SHA
    assert str(args.repo_path) == str(repo)


def test_rebase_stopping_on_changelog_without_the_union_attribute(
    tmp_path: Path, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Main and the branch both append after Beta, so the rebase really stops.

    The branch's second commit touches only CHANGELOG.md, so resolving the stop
    with main's text leaves it empty: ``rebase --continue`` must cope.
    """
    after_beta = "- Beta fix (#2).\n\n"
    scenario = build_release_moved_repo(
        tmp_path,
        make_git_repo,
        union=False,
        split_branch_commits=True,
        main_changelog=CL_BASE.replace(
            after_beta, f"{after_beta}- Delta fix (#4).\n\n"
        ),
    )
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) == TICKET

    assert origin_file(scenario, "CHANGELOG.md") == CL_BASE.replace(
        after_beta, f"{after_beta}- Delta fix (#4).\n\n- Gamma fix (#3).\n\n"
    )
    assert origin_file(scenario, "src/app.py") == "def app():\n    return 2\n"
    assert origin_file(scenario, "src/other.py") == "OTHER = 2\n"
    assert payloads(OrchestratorEventType.PR_ACTION_FAILED) == []
    assert_no_scratch_left(scenario)


def test_stale_registered_scratch_worktree_is_replaced(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = make_client(scenario.clone)
    stale = scratch_path(client)
    stale.parent.mkdir(parents=True, exist_ok=True)
    git_in(scenario.clone, "worktree", "add", "--detach", str(stale), scenario.base_sha)
    (stale / "leftover.txt").write_text("crashed run\n", encoding="utf-8")
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(client)) == TICKET

    assert origin_file(scenario, "CHANGELOG.md") == CL_EXPECTED
    assert_no_scratch_left(scenario)


def test_repair_uses_its_own_identity_and_ignores_client_hooks(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing_hooks(scenario.clone)
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) == TICKET

    new_tip = origin_tip(scenario)
    rebuild, rebased = git_in(
        scenario.origin, "log", "-2", "--format=%an|%ae|%cn|%ce|%s", new_tip
    ).splitlines()
    # The rebuild commit is authored and committed by the repair identity; the
    # rebased branch commit keeps its author but is committed by it.
    assert rebuild.startswith(f"{_REPAIR_IDENTITY}|{_REPAIR_IDENTITY}|")
    assert not rebased.startswith(_REPAIR_IDENTITY)
    assert rebased.split("|")[2:4] == _REPAIR_IDENTITY.split("|")


def test_crlf_changelog_is_preserved_byte_for_byte(
    tmp_path: Path, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = build_release_moved_repo(tmp_path, make_git_repo, changelog_eol="\r\n")
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) == TICKET

    assert origin_bytes(scenario, "CHANGELOG.md") == CL_EXPECTED.replace(
        "\n", "\r\n"
    ).encode("utf-8")


def test_mixed_line_endings_fail_closed_through_git(
    tmp_path: Path, make_git_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One CRLF line in main: git must hand the rebuild the CR, not normalise it."""
    first, rest = CL_MAIN.split("\n", 1)
    scenario = build_release_moved_repo(
        tmp_path, make_git_repo, main_changelog=f"{first}\r\n{rest}"
    )
    log: list[LogEntry] = []
    FakeGhHead(log, oid=scenario.branch_sha).install(monkeypatch)
    FakeArmScript(scenario.clone)

    assert dispatch_repair(make_repair_job(make_client(scenario.clone))) is None

    (failed,) = payloads(OrchestratorEventType.PR_ACTION_FAILED)
    assert failed["disposition"] == D.CHANGELOG_UNPARSEABLE.value
    assert "mixed line endings" in failed["error"]
    assert origin_tip(scenario) == scenario.branch_sha
    assert_no_scratch_left(scenario)


def test_real_clean_mode_push_failure_never_touches_the_ledger(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeGhHead([], oid=scenario.branch_sha).install(monkeypatch)
    arm = FakeArmScript(scenario.clone)
    worktree = tmp_path / "ticket-wt"
    task = _clean_task(scenario, worktree, scenario.branch_sha)
    ledger_path = worktree / LEDGER_RELATIVE_PATH
    before = ledger_path.read_bytes()
    client = make_client(scenario.clone, review=ReviewConfig(convergence="clean"))

    def rejected(*_args: Any, **_kw: Any) -> None:
        raise repair_engine.RepairStopError(D.PUSH_REJECTED, "rejected for test")

    monkeypatch.setattr(repair_engine, "_push_with_lease", rejected)

    assert dispatch_repair(make_repair_job(client, task=task)) is None

    assert ledger_path.read_bytes() == before
    assert arm.calls() == []
    (failed,) = payloads(OrchestratorEventType.PR_ACTION_FAILED)
    assert failed["disposition"] == "push_rejected"


def test_real_clean_mode_ledger_is_persisted_before_arm(
    scenario: ReleaseMovedRepo, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    FakeGhHead([], oid=scenario.branch_sha).install(monkeypatch)
    worktree = tmp_path / "ticket-wt"
    task = _clean_task(scenario, worktree, scenario.branch_sha)
    ledger_path = worktree / LEDGER_RELATIVE_PATH
    seen_at_arm: list[str | None] = []
    real_arm = repair_engine._run_arm

    def spy_arm(script: Path, pr: int, scratch: Path, new_sha: str) -> Any:
        ledger = load_ledger(ledger_path)
        seen_at_arm.append(None if ledger is None else ledger.last_clean_sha)
        return real_arm(script, pr, scratch, new_sha)

    FakeArmScript(scenario.clone)
    monkeypatch.setattr(repair_engine, "_run_arm", spy_arm)
    client = make_client(scenario.clone, review=ReviewConfig(convergence="clean"))

    assert dispatch_repair(make_repair_job(client, task=task)) == TICKET

    assert seen_at_arm == [origin_tip(scenario)]
