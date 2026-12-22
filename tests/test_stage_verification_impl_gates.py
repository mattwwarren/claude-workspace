"""Tests for cw.stage_verification.impl_gates: guards, gates 1-2, quality gates,
    mappers (#3061).

Real ``git`` repos through ``tests/_git_sandbox`` and stubs under the per-test
HOME: no real ``gh``, ``codex`` or repo gate runs.
"""

from __future__ import annotations

import ast
import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.auto_dev_result.schema._vocab import (
    EMPTY_DIFF_BLOCKER_REASON,
    EMPTY_DIFF_STATUS,
    PLAN_SCOPE_DRIFT_BLOCKER_REASON,
)
from cw.branch_git_facts import git_facts
from cw.codex_fix_loop.commit import _git_commit
from cw.codex_fix_loop.gate_autofix import HookRewritePolicy
from cw.codex_fix_loop.gates import GateScope, plan_cycle_gates, run_cycle_gates
from cw.codex_fix_loop.hook_failure import as_hook_failure
from cw.codex_review import (
    CODEX_ERROR,
    CODEX_FIX_DIRTY_START,
    CODEX_FIX_GROWTH_BUDGET,
    CODEX_FIX_HOOK_FAILED,
    CODEX_FIX_REVERTED_BRANCH,
    CODEX_FIX_SCOPE_DRIFT,
    CODEX_FIX_SCOPE_VIOLATION,
)
from cw.models import TicketTask
from cw.models.review_feedback import ReviewFeedback
from cw.stage_verification import impl_gates as _gates_module
from cw.stage_verification.baseline import (
    CycleBaseline,
    DirtyStart,
    capture_cycle_baseline,
)
from cw.stage_verification.fence import FenceBreach, staged_set_breach
from cw.stage_verification.impl_block import (
    IMPL_FAILED,
    PLAN_MISSING,
    REPAIRABLE_KINDS,
    ImplBlock,
    RefusalKind,
)
from cw.stage_verification.impl_gates import (
    MIN_SCOPE_SCRIPT_VERSION,
    check_empty_diff,
    check_on_branch,
    check_plan_present,
    commit_failure_block,
    dirty_start_block,
    fence_block,
    measure_installed_scope,
    no_plan_sensitive_block,
    resolve_guard_script,
    run_quality_gates,
    run_scope_conformance,
    staged_totals,
)
from cw.stage_verification.push import push_and_verify_head
from tests._codex_review_helpers import (
    _install_pre_commit_hook,
    fresh_impl_repo,
    install_home_prep_pr_state,
    install_home_scope_script,
)
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.scope_grant_builders import install_real_guard_script
from tests._shared.secret_cut_cases import CUT_LEAK_MARKER, CUT_SECRET_CASES
from tests._shared.workflow_text import _REPO_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable

_BRANCH = "dev/T-1"
_PLAN = "## Files Modified\n\n- src/a.py\n"
_SCOPE = GateScope(ticket_id="T-1", client="test", session_id="s-1", cycle=0)
_VERDICT = {
    "triggered": True,
    "extra_files": ["z/one.py", "z/two.py"],
    "allowed_extra": 1,
    "plan_file_count": 1,
    "delivered_file_count": 3,
    "approved_extra_files": [],
}
_REVIEW_WORDING = ("requeue REVIEW", "cw review settle", "fix cycle")


def _feedback() -> ReviewFeedback:
    return ReviewFeedback(
        repo="o/r",
        pr_number=1,
        reviewed_sha="a" * 40,
        captured_at=datetime(2026, 11, 1, tzinfo=UTC),
        report="red",
    )


def _task(**updates: Any) -> TicketTask:
    return TicketTask(ticket_id="T-1", client="test", **updates)


@pytest.fixture
def repo(make_git_repo: Callable[..., Path]) -> Path:
    worktree, _origin = fresh_impl_repo(make_git_repo, "gates-wt", _BRANCH)
    return worktree


def _stage(repo: Path, relative: str = "src/a.py", text: str = "x = 1\n") -> None:
    target = repo / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    git_in(repo, "add", "-A")


def _scope(
    repo: Path,
    tmp_path: Path,
    *,
    task: TicketTask | None = None,
    plan_text: str | None = _PLAN,
    touched: tuple[str, ...] = ("src/a.py",),
) -> tuple[ImplBlock | None, list[str]]:
    return run_scope_conformance(
        repo,
        task=task or _task(),
        plan_text=plan_text,
        touched=touched,
        scratch=tmp_path / "scratch",
    )


_EXTRAS = tuple(f"z/extra_{n}.py" for n in range(6))
_WIDENED = _PLAN + "".join(f"- {path}\n" for path in _EXTRAS)


def _write_cw(repo: Path, name: str, text: str) -> None:
    target = repo / ".cw" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


class TestGate2MeasuresAScratchCopy:
    """#3920: the real script, fed the plan text and never a live file."""

    def test_gate_2_measures_the_given_text_not_the_file_on_disk(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_real_guard_script()
        _write_cw(repo, "plan.md", _WIDENED)
        block, _ = _scope(repo, tmp_path, touched=("src/a.py", *_EXTRAS))
        assert block is not None
        assert block.reason == PLAN_SCOPE_DRIFT_BLOCKER_REASON
        for path in _EXTRAS:
            assert f"- {path}" in block.details

    def test_a_pyproject_under_cw_cannot_raise_the_allowance(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_real_guard_script()
        _write_cw(repo, "plan.md", _PLAN)
        _write_cw(
            repo, "pyproject.toml", "[tool.cw.scope_conformance]\nabs_floor = 999\n"
        )
        block, _ = _scope(repo, tmp_path, touched=("src/a.py", *_EXTRAS))
        assert block is not None
        assert block.reason == PLAN_SCOPE_DRIFT_BLOCKER_REASON

    def test_the_worktree_thresholds_still_apply(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_real_guard_script()
        touched = ("src/a.py", "z/one.py")
        assert _scope(repo, tmp_path / "default", touched=touched)[0] is None
        (repo / "pyproject.toml").write_text(
            "[tool.cw.scope_conformance]\nabs_floor = 0\n", encoding="utf-8"
        )
        block, _ = _scope(repo, tmp_path / "tuned", touched=touched)
        assert block is not None
        assert block.reason == PLAN_SCOPE_DRIFT_BLOCKER_REASON


class TestNoPlanSensitiveBlock:
    """#3536: the repair fence calls the public ``fence.scope_violations``."""

    def test_an_out_of_scope_path_with_no_registry_fails_closed(
        self, repo: Path
    ) -> None:
        block = no_plan_sensitive_block(
            repo,
            touched=["src/a.py"],
            allowed_files=frozenset(),
            scope_tier="small",
            default_branch="no-such-branch",
        )

        assert block is not None
        assert block.reason == CODEX_FIX_SCOPE_VIOLATION
        assert "src/a.py" in block.details

    def test_an_allowed_path_is_not_blocked(self, repo: Path) -> None:
        block = no_plan_sensitive_block(
            repo,
            touched=["src/a.py"],
            allowed_files=frozenset({"src/a.py"}),
            scope_tier="small",
            default_branch="no-such-branch",
        )

        assert block is None

    def test_no_private_commit_symbol_is_imported(self) -> None:
        source = Path(_gates_module.__file__).read_text(encoding="utf-8")
        private = [
            alias.name
            for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.ImportFrom)
            and node.module == "cw.codex_fix_loop.commit"
            for alias in node.names
            if alias.name.startswith("_")
        ]

        assert private == []


class TestPlanPresent:
    def test_plan_missing_blocks_a_non_repair_row(self) -> None:
        block = check_plan_present(None, _task())
        assert block is not None
        assert block.reason == PLAN_MISSING

    def test_plan_present_passes(self) -> None:
        assert check_plan_present("plan", _task()) is None

    def test_adopted_repair_carve_out_allows_no_plan(self) -> None:
        task = _task(branch=_BRANCH, review_feedback=_feedback())
        assert check_plan_present(None, task) is None

    def test_recover_red_pr_row_without_branch_still_blocks(self) -> None:
        block = check_plan_present(None, _task(review_feedback=_feedback()))
        assert block is not None
        assert block.reason == PLAN_MISSING


class TestPreTurnGuards:
    def test_on_the_expected_branch_passes(self, repo: Path) -> None:
        assert check_on_branch(repo, _BRANCH) is None

    def test_detached_head_blocks_before_the_turn(self, repo: Path) -> None:
        git_in(repo, "checkout", "--detach")
        block = check_on_branch(repo, _BRANCH)
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "detached" in block.details

    def test_branch_mismatch_blocks(self, repo: Path) -> None:
        block = check_on_branch(repo, "dev/other")
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert _BRANCH in block.details
        assert "dev/other" in block.details

    def test_a_worktree_on_the_row_base_is_refused(self, repo: Path) -> None:
        """S3b (#3840): the row's base is refused with its own message."""
        block = check_on_branch(
            repo, "dev/other", default_branch="main", base_branch=_BRANCH
        )
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "this row's base branch" in block.details
        assert _BRANCH in block.details

    def test_a_null_row_keeps_the_default_branch_message(self, repo: Path) -> None:
        """Null row: base equals the client default, so the default message wins."""
        block = check_on_branch(
            repo, "dev/other", default_branch=_BRANCH, base_branch=_BRANCH
        )
        assert block is not None
        assert "configured default branch" in block.details
        assert "this row's base" not in block.details

    def test_a_distinct_row_base_does_not_block_the_expected_branch(
        self, repo: Path
    ) -> None:
        assert (
            check_on_branch(repo, _BRANCH, default_branch="main", base_branch="epic/x")
            is None
        )

    def test_push_detached_head_fails_closed_via_synthetic_marker(
        self, repo: Path
    ) -> None:
        git_in(repo, "checkout", "--detach")
        with pytest.raises(subprocess.CalledProcessError) as excinfo:
            push_and_verify_head(repo, git_in(repo, "rev-parse", "HEAD"))
        assert "SYNTHETIC (detached HEAD" in str(excinfo.value.stderr)


class TestGate1:
    def test_empty_net_diff_is_empty_diff_blocked(self, repo: Path) -> None:
        base = git_facts(repo, "main")["fork_point"]
        block = check_empty_diff(repo, base)
        assert block is not None
        assert block.status == EMPTY_DIFF_STATUS
        assert block.reason == EMPTY_DIFF_BLOCKER_REASON

    def test_passes_on_nonempty_staged_diff_vs_fork(self, repo: Path) -> None:
        base = git_facts(repo, "main")["fork_point"]
        _stage(repo)
        assert check_empty_diff(repo, base) is None

    def test_staged_totals_count_files_and_lines(self, repo: Path) -> None:
        base = git_facts(repo, "main")["fork_point"]
        _stage(repo, "src/a.py", "a\nb\n")
        _stage(repo, "src/b.py", "c\n")
        assert staged_totals(repo, base) == (2, 3)


class TestGate2:
    def test_exit0_empty_extra_files_passes(self, repo: Path, tmp_path: Path) -> None:
        install_home_scope_script(
            0, json.dumps({**_VERDICT, "triggered": False, "extra_files": []}), ""
        )
        assert _scope(repo, tmp_path) == (None, [])

    def test_exit1_valid_verdict_parks_plan_scope_drift(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(1, json.dumps(_VERDICT), "")
        block, friction = _scope(repo, tmp_path)
        assert block is not None
        assert block.reason == PLAN_SCOPE_DRIFT_BLOCKER_REASON
        assert "z/one.py" in block.details
        assert "z/two.py" in block.details
        assert friction == []

    def test_exit1_without_valid_json_is_impl_failed_tooling_failure(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(1, "not json", "traceback")
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "traceback" in block.details

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_exit1_tooling_failure_redacts_a_secret_straddling_the_cut(
        self, repo: Path, tmp_path: Path, secret: str, marker: str
    ) -> None:
        # Stub supplies stderr only: just the ``redacted_tail`` swap turns it green.
        install_home_scope_script(1, "not json", secret)
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert CUT_LEAK_MARKER not in block.details
        assert marker in block.details

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_unlisted_exit_redacts_a_secret_straddling_the_cut(
        self, repo: Path, tmp_path: Path, secret: str, marker: str
    ) -> None:
        install_home_scope_script(7, "", secret)
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert CUT_LEAK_MARKER not in block.details
        assert marker in block.details

    def test_exit1_json_without_triggered_key_is_a_tooling_failure(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(1, json.dumps({"extra_files": []}), "")
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert block.reason == IMPL_FAILED

    def test_exit0_with_extra_files_within_allowance_adds_growth_friction(
        self, repo: Path, tmp_path: Path
    ) -> None:
        verdict = {**_VERDICT, "triggered": False, "extra_files": ["z/one.py"]}
        install_home_scope_script(0, json.dumps(verdict), "")
        block, friction = _scope(repo, tmp_path)
        assert block is None
        assert friction == ["impl_scope_growth: z/one.py"]

    def test_exit0_with_unparseable_stdout_passes(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(0, "garbage", "")
        assert _scope(repo, tmp_path) == (None, [])

    def test_exit2_is_friction_unparsed_not_a_block(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(2, "", "no files-modified section")
        block, friction = _scope(repo, tmp_path)
        assert block is None
        assert friction == [
            "impl_scope_conformance_unparsed: no files-modified section"
        ]

    def test_exit_vocabulary_is_exhaustive(self, repo: Path, tmp_path: Path) -> None:
        install_home_scope_script(7, "", "weird")
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "7" in block.details

    @pytest.mark.parametrize(
        "marker",
        [
            None,
            "# cw-script-version: 1.5",
            "# cw-script-version: abc",
            "# cw-script-version: 1234567",
            "# cw-script-version: 2",
            "# cw-script-version: 3",
            "# cw-script-version: 4 trailing",
        ],
    )
    def test_stale_or_missing_marker_blocks_impl_failed_headless_block(
        self, repo: Path, tmp_path: Path, marker: str | None
    ) -> None:
        script = install_home_scope_script(0, "{}", "")
        lines = script.read_text(encoding="utf-8").splitlines()
        lines[1] = marker if marker is not None else "# no marker"
        script.write_text("\n".join(lines) + "\n", encoding="utf-8")
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "HEADLESS BLOCK" in block.details
        assert str(MIN_SCOPE_SCRIPT_VERSION) in block.details

    def test_an_unreadable_script_is_a_stale_marker(
        self, repo: Path, tmp_path: Path
    ) -> None:
        script = install_home_scope_script(0, "{}", "")
        script.write_bytes(b"\xff\xfe\x00 not utf-8")
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert "HEADLESS BLOCK" in block.details

    def test_a_script_that_cannot_launch_is_impl_failed(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(0, "{}", "")
        with patch(
            "cw.stage_verification.impl_gates.subprocess.run",
            side_effect=OSError("no exec"),
        ):
            block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "no exec" in block.details

    def test_marker_on_line_six_is_missing(self, repo: Path, tmp_path: Path) -> None:
        script = install_home_scope_script(0, "{}", "")
        text = "#!/usr/bin/env python3\n" + "#\n" * 5 + "# cw-script-version: 4\n"
        script.write_text(text + "import sys\n", encoding="utf-8")
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert "HEADLESS BLOCK" in block.details

    def test_script_absent_is_friction_and_skipped(
        self, repo: Path, tmp_path: Path
    ) -> None:
        block, friction = _scope(repo, tmp_path)
        assert block is None
        assert friction == ["check_plan_scope_conformance: script absent, skipped"]

    def test_repair_row_without_plan_skips_with_friction(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(1, json.dumps(_VERDICT), "")
        task = _task(branch=_BRANCH, review_feedback=_feedback())
        block, friction = _scope(repo, tmp_path, task=task, plan_text=None)
        assert block is None
        assert friction == ["impl_scope_conformance_skipped_repair_entry"]

    def test_repair_row_with_plan_still_runs(self, repo: Path, tmp_path: Path) -> None:
        install_home_scope_script(1, json.dumps(_VERDICT), "")
        task = _task(branch=_BRANCH, review_feedback=_feedback())
        block, _ = _scope(repo, tmp_path, task=task)
        assert block is not None
        assert block.reason == PLAN_SCOPE_DRIFT_BLOCKER_REASON

    def test_repo_local_script_wins_over_the_home_copy(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(1, json.dumps(_VERDICT), "")
        local = repo / ".claude" / "scripts" / "check_plan_scope_conformance.py"
        local.parent.mkdir(parents=True)
        local.write_text(
            "# cw-script-version: 4\nimport sys\nsys.exit(0)\n", encoding="utf-8"
        )
        assert _scope(repo, tmp_path) == (None, [])

    def test_runs_with_sys_executable_and_scratch_files_outside_the_worktree(
        self, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GIT_DIR", str(tmp_path / "decoy.git"))
        log = tmp_path / "argv.json"
        script = Path.home() / ".claude" / "scripts" / "check_plan_scope_conformance.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            "# cw-script-version: 4\n"
            "import json, os, sys\n"
            "plan = sys.argv[sys.argv.index('--plan') + 1]\n"
            "seen = {'argv': sys.argv, 'exe': sys.executable, 'cwd': os.getcwd(),\n"
            "        'git_dir': 'GIT_DIR' in os.environ,\n"
            "        'plan_text': open(plan).read()}\n"
            f"json.dump(seen, open({str(log)!r}, 'w'))\n"
            "print(json.dumps({'triggered': False, 'extra_files': []}))\n",
            encoding="utf-8",
        )
        assert _scope(repo, tmp_path, touched=("b.py", "a.py"))[0] is None
        seen = json.loads(log.read_text(encoding="utf-8"))
        argv = seen["argv"]
        assert seen["exe"]
        assert seen["cwd"] == str(repo.resolve())
        assert seen["git_dir"] is False
        touched_file = Path(argv[argv.index("--touched-files") + 1])
        assert touched_file.read_text(encoding="utf-8").splitlines() == ["a.py", "b.py"]
        assert repo not in touched_file.parents
        plan_copy = Path(argv[argv.index("--plan") + 1])
        assert plan_copy == tmp_path / "scratch" / "plan.md"
        assert seen["plan_text"] == _PLAN
        assert repo not in plan_copy.parents
        assert "--approved-extra-files" not in argv

    def test_an_unusable_scratch_directory_is_impl_failed(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(0, "{}", "")
        (tmp_path / "scratch").write_text("not a directory", encoding="utf-8")
        block, _ = _scope(repo, tmp_path)
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "the scope-conformance script did not run" in block.details

    def test_approved_extra_files_bound_by_ancestry(
        self, repo: Path, tmp_path: Path
    ) -> None:
        log = tmp_path / "argv.json"
        script = Path.home() / ".claude" / "scripts" / "check_plan_scope_conformance.py"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text(
            "# cw-script-version: 4\n"
            "import json, sys\n"
            f"json.dump(sys.argv, open({str(log)!r}, 'w'))\n"
            "print(json.dumps({'triggered': False, 'extra_files': []}))\n",
            encoding="utf-8",
        )
        head = git_in(repo, "rev-parse", "HEAD")
        task = _task(
            scope_drift_approved_extra_files=["z/ok.py"],
            scope_drift_approved_head=head,
        )
        block, friction = _scope(repo, tmp_path, task=task)
        assert (block, friction) == (None, [])
        argv = json.loads(log.read_text(encoding="utf-8"))
        approved = Path(argv[argv.index("--approved-extra-files") + 1])
        assert approved.read_text(encoding="utf-8").splitlines() == ["z/ok.py"]

    @pytest.mark.parametrize("head", ["not-a-sha", "0" * 40, "A" * 40, ""])
    def test_non_ancestor_or_malformed_approved_head_is_dropped_with_friction(
        self, repo: Path, tmp_path: Path, head: str
    ) -> None:
        install_home_scope_script(0, json.dumps({"extra_files": []}), "")
        task = _task(
            scope_drift_approved_extra_files=["z/ok.py"],
            scope_drift_approved_head=head,
        )
        block, friction = _scope(repo, tmp_path, task=task)
        assert block is None
        assert len(friction) == 1
        assert friction[0].startswith("scope_drift_approval_stale: ")

    def test_approval_without_a_head_is_dropped_with_friction(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_scope_script(0, "{}", "")
        task = _task(scope_drift_approved_extra_files=["z/ok.py"])
        _, friction = _scope(repo, tmp_path, task=task)
        assert friction[0].startswith("scope_drift_approval_stale: ")


class TestQualityGates:
    def _run(
        self, repo: Path, tokens: list[str], *, stage: bool = True
    ) -> ImplBlock | None:
        baseline = capture_cycle_baseline(repo)
        assert isinstance(baseline, CycleBaseline)
        plan = plan_cycle_gates(repo, _SCOPE)
        if stage:
            _stage(repo)
        return run_quality_gates(
            plan,
            worktree=repo,
            baseline=baseline,
            scope=_SCOPE,
            tokens=tokens,
            touched=frozenset({"src/a.py"}),
        )

    def test_red_parks_impl_failed_with_verbatim_gate_output(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_prep_pr_state(
            tmp_path / "state", ("lint", "echo boom-output-xyz; exit 1", 5.0)
        )
        block = self._run(repo, [])
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "`lint`" in block.details
        assert "exit code 1" in block.details
        assert "boom-output-xyz" in block.details
        assert not any(word in block.details for word in _REVIEW_WORDING)

    def test_dirtied_parks_impl_failed(self, repo: Path, tmp_path: Path) -> None:
        install_home_prep_pr_state(
            tmp_path / "state", ("fmt", "echo changed > src/a.py", 5.0)
        )
        block = self._run(repo, [])
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "changed files" in block.details

    def test_unavailable_script_missing_parks_impl_failed(self, repo: Path) -> None:
        block = self._run(repo, [])
        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "could not be run" in block.details

    def test_zero_gates_adds_none_detected_friction(
        self, repo: Path, tmp_path: Path
    ) -> None:
        install_home_prep_pr_state(tmp_path / "state")
        tokens: list[str] = []
        assert self._run(repo, tokens) is None
        assert tokens == ["codex_fix_gates_none_detected"]

    def test_green_gate_passes(self, repo: Path, tmp_path: Path) -> None:
        install_home_prep_pr_state(tmp_path / "state", ("lint", "true", 5.0))
        assert self._run(repo, []) is None

    def test_a_red_gate_block_is_repairable(self, repo: Path, tmp_path: Path) -> None:
        install_home_prep_pr_state(tmp_path / "state", ("lint", "exit 1", 5.0))
        block = self._run(repo, [])
        assert block is not None
        assert block.kind is RefusalKind.QUALITY_GATE_RED
        assert block.kind in REPAIRABLE_KINDS

    def test_repairable_kinds_are_exactly_the_gate_kinds(self) -> None:
        assert {
            RefusalKind.QUALITY_GATE_RED,
            RefusalKind.RUFF,
            RefusalKind.MYPY_TOUCHED,
            RefusalKind.MYPY_BASELINE,
        } == REPAIRABLE_KINDS

    @pytest.mark.parametrize(
        ("gate", "command"),
        [
            ("fmt", "echo changed > src/a.py"),
            ("detect-secrets", "echo found; exit 1"),
            ("scan", "echo 'leak: gitleaks found one'; exit 1"),
        ],
    )
    def test_dirtied_and_secret_scanner_blocks_are_not_repairable(
        self, repo: Path, tmp_path: Path, gate: str, command: str
    ) -> None:
        install_home_prep_pr_state(tmp_path / "state", (gate, command, 5.0))
        block = self._run(repo, [])
        assert block is not None
        assert block.kind is RefusalKind.OTHER
        assert block.kind not in REPAIRABLE_KINDS

    def test_an_unavailable_block_is_not_repairable(self, repo: Path) -> None:
        block = self._run(repo, [])
        assert block is not None
        assert block.kind is RefusalKind.OTHER

    @pytest.mark.parametrize("command", ["exit 1", "echo x > src/a.py"])
    def test_never_parks_codex_fix_gate_failed(
        self, repo: Path, tmp_path: Path, command: str
    ) -> None:
        install_home_prep_pr_state(tmp_path / "state", ("g", command, 5.0))
        block = self._run(repo, [])
        assert block is not None
        assert block.reason != "codex_fix_gate_failed"


def _breach(reason: str, *paths: str, restorable: bool = True) -> FenceBreach:
    return FenceBreach(
        reason,
        paths,
        "codex fix cycle 0 detail; requeue REVIEW or cw review settle",
        "requeue REVIEW, `cw review settle <payload>`",
        restorable=restorable,
    )


class TestFenceBlock:
    @pytest.mark.parametrize(
        ("breach", "needle"),
        [
            (_breach(CODEX_FIX_SCOPE_DRIFT, "src/x.py"), "Files Modified"),
            (_breach(CODEX_FIX_REVERTED_BRANCH, "src/x.py"), "default-branch"),
            (
                FenceBreach(
                    CODEX_FIX_GROWTH_BUDGET,
                    ("src/x.py",),
                    "added code\n- src/x.py:3 new function: def f()\n- net +99",
                    "hint: requeue REVIEW",
                ),
                "net +99",
            ),
            (
                _breach(CODEX_FIX_SCOPE_DRIFT, "src/x.py", restorable=False),
                "staged set",
            ),
            (_breach("something_new", "src/x.py"), "something_new"),
        ],
    )
    def test_maps_reason_to_impl_text_and_never_surfaces_review_hints(
        self, breach: FenceBreach, needle: str
    ) -> None:
        block = fence_block(breach)
        assert block.reason == breach.reason
        assert needle in block.details
        assert "src/x.py" in block.details
        assert not any(word in block.details for word in _REVIEW_WORDING)

    def test_real_staged_set_breach_never_leaks_review_text(self) -> None:
        breach = staged_set_breach(
            frozenset({"a.py"}), frozenset({"b.py"}), 0, start_head="a" * 40
        )
        block = fence_block(breach)
        assert "a.py" in block.details
        assert "b.py" in block.details
        assert not any(word in block.details for word in _REVIEW_WORDING)

    def test_dirty_start_text_lists_markers_unmerged_and_dirty_paths(
        self, repo: Path
    ) -> None:
        (repo / "stray.txt").write_text("x", encoding="utf-8")
        start = capture_cycle_baseline(repo)
        assert not isinstance(start, CycleBaseline)
        block = dirty_start_block(start)
        assert block.reason == CODEX_FIX_DIRTY_START
        assert "stray.txt" in block.details
        assert not any(word in block.details for word in _REVIEW_WORDING)

    def test_a_long_dirty_listing_is_capped(self) -> None:
        dirty = tuple(f"?? file{i}.txt" for i in range(25))
        block = dirty_start_block(DirtyStart(markers=(), unmerged=(), dirty=dirty))
        assert "file0.txt" in block.details
        assert "file24.txt" not in block.details
        assert "and 5 more" in block.details

    def test_dirty_start_text_names_markers_and_unmerged(self) -> None:
        block = dirty_start_block(
            DirtyStart(
                markers=("MERGE_HEAD",), unmerged=("conflict.py",), dirty=(" M a.py",)
            )
        )
        assert "MERGE_HEAD" in block.details
        assert "conflict.py" in block.details
        assert " M a.py" in block.details


class TestCommitFailure:
    def _hook_failure(self, repo: Path, script: str) -> subprocess.CalledProcessError:
        _install_pre_commit_hook(repo, script)
        _stage(repo)
        with pytest.raises(subprocess.CalledProcessError) as excinfo:
            _git_commit(repo, "msg")
        return as_hook_failure(repo, excinfo.value, 0)

    def test_hook_failure_parks_codex_fix_hook_failed_via_as_hook_failure(
        self, repo: Path
    ) -> None:
        exc = self._hook_failure(
            repo, "#!/bin/sh\necho 'lint: src/a.py is wrong' >&2\nexit 1\n"
        )
        block = commit_failure_block(exc)
        assert block.reason == CODEX_FIX_HOOK_FAILED
        assert "lint: src/a.py is wrong" in block.details
        assert "Nothing was committed or pushed" in block.details
        assert not any(w in block.details for w in ("requeue REVIEW", "settle"))

    def test_hook_secret_scanner_output_is_withheld(self, repo: Path) -> None:
        exc = self._hook_failure(
            repo, "#!/bin/sh\necho 'gitleaks: AKIAEXAMPLESECRET found' >&2\nexit 1\n"
        )
        block = commit_failure_block(exc)
        assert block.reason == CODEX_FIX_HOOK_FAILED
        assert "AKIAEXAMPLESECRET" not in block.details
        assert "secret-scanning" in block.details

    def test_plain_git_failure_is_codex_error(self) -> None:
        exc = subprocess.CalledProcessError(
            128, "commit", output="", stderr="fatal: boom"
        )
        block = commit_failure_block(exc)
        assert block.reason == CODEX_ERROR
        assert "fatal: boom" in block.details

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_plain_git_failure_redacts_a_secret_straddling_the_cut(
        self, secret: str, marker: str
    ) -> None:
        exc = subprocess.CalledProcessError(128, "commit", output="", stderr=secret)
        block = commit_failure_block(exc)
        assert block.reason == CODEX_ERROR
        assert CUT_LEAK_MARKER not in block.details
        assert marker in block.details


# --- hook rewrite (#3684, #3686): IMPL opts in to the RECHECK policy -----------


class TestHookRewritePinned:
    def test_a_red_hook_rewrite_is_accepted_under_recheck(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """A rewrite inside ``touched`` is accepted after one green re-run."""
        log = tmp_path / "ran.log"
        hook = (
            f"echo ran >> {log}; "
            "grep -q '^x = 2$' src/a.py || { printf 'x = 2\\n' > src/a.py; exit 1; }"
        )
        install_home_prep_pr_state(tmp_path / "state", ("fmt", hook, 5.0))
        baseline = capture_cycle_baseline(repo)
        assert isinstance(baseline, CycleBaseline)
        plan = plan_cycle_gates(repo, _SCOPE)
        _stage(repo)
        tokens: list[str] = []
        with patch.object(
            _gates_module, "run_cycle_gates", wraps=run_cycle_gates
        ) as spy:
            block = run_quality_gates(
                plan,
                worktree=repo,
                baseline=baseline,
                scope=_SCOPE,
                tokens=tokens,
                touched=frozenset({"src/a.py"}),
            )

        assert block is None
        assert spy.call_args.kwargs["hook_rewrite"] is HookRewritePolicy.RECHECK
        assert log.read_text(encoding="utf-8").splitlines() == ["ran", "ran"]
        assert tokens == ["codex_fix_gate_autofixed"]

    def test_a_rewrite_outside_touched_is_still_rejected(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """A rewrite that creates a path outside ``touched`` parks, with no re-run."""
        log = tmp_path / "ran.log"
        hook = f"echo ran >> {log}; printf 'y = 1\\n' > src/other.py; exit 1"
        install_home_prep_pr_state(tmp_path / "state", ("fmt", hook, 5.0))
        baseline = capture_cycle_baseline(repo)
        assert isinstance(baseline, CycleBaseline)
        plan = plan_cycle_gates(repo, _SCOPE)
        _stage(repo)
        block = run_quality_gates(
            plan,
            worktree=repo,
            baseline=baseline,
            scope=_SCOPE,
            tokens=[],
            touched=frozenset({"src/a.py"}),
        )

        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "exit code 1" in block.details
        assert log.read_text(encoding="utf-8").splitlines() == ["ran"]

    def test_an_opted_out_gate_parks_with_the_original_failure(
        self, repo: Path, tmp_path: Path
    ) -> None:
        """``quality_gates.accept_hook_rewrite.<gate>: false`` parks at IMPL (#3689)."""
        log = tmp_path / "ran.log"
        hook = (
            f"echo ran >> {log}; "
            "grep -q '^x = 2$' src/a.py || { printf 'x = 2\\n' > src/a.py; exit 1; }"
        )
        install_home_prep_pr_state(tmp_path / "state", ("fmt", hook, 5.0))
        commit_tracked_file(
            repo,
            ".claude/project-config.yaml",
            "quality_gates:\n  accept_hook_rewrite:\n    fmt: false\n",
        )
        baseline = capture_cycle_baseline(repo)
        assert isinstance(baseline, CycleBaseline)
        plan = plan_cycle_gates(repo, _SCOPE)
        _stage(repo)
        tokens: list[str] = []
        with patch.object(
            _gates_module, "run_cycle_gates", wraps=run_cycle_gates
        ) as spy:
            block = run_quality_gates(
                plan,
                worktree=repo,
                baseline=baseline,
                scope=_SCOPE,
                tokens=tokens,
                touched=frozenset({"src/a.py"}),
            )

        assert block is not None
        assert block.reason == IMPL_FAILED
        assert "exit code 1" in block.details
        assert spy.call_args.kwargs["hook_rewrite"] is HookRewritePolicy.RECHECK
        assert log.read_text(encoding="utf-8").splitlines() == ["ran"]
        assert tokens == []


class TestResolveGuardScript:
    """The guard-script resolution the staleness module shares (#3529)."""

    def test_an_absent_script_has_no_path(self, repo: Path) -> None:
        resolved = resolve_guard_script(repo, "check_nothing.py", 2)
        assert resolved.path is None
        assert resolved.marker_ok is False

    def test_a_script_with_a_stale_marker_is_found_but_not_ok(self, repo: Path) -> None:
        script = repo / ".claude" / "scripts" / "check_x.py"
        script.parent.mkdir(parents=True)
        script.write_text("# cw-script-version: 1\n", encoding="utf-8")
        resolved = resolve_guard_script(repo, "check_x.py", 2)
        assert resolved.path == script
        assert resolved.marker_ok is False

    def test_a_script_at_the_minimum_marker_is_ok(self, repo: Path) -> None:
        script = repo / ".claude" / "scripts" / "check_x.py"
        script.parent.mkdir(parents=True)
        script.write_text("# cw-script-version: 2\n", encoding="utf-8")
        resolved = resolve_guard_script(repo, "check_x.py", 2)
        assert resolved.path == script
        assert resolved.marker_ok is True


class TestPlanIdentityNote:
    """The ``identity_unresolved:`` marker rides on a ``plan_missing`` block only."""

    def test_unresolved_identity_is_named_on_a_plan_missing_block(self) -> None:
        from cw.stage_verification.impl_gates import (
            PLAN_IDENTITY_NOTE,
            note_plan_identity,
        )

        original = check_plan_present(None, _task())
        assert original is not None
        noted = note_plan_identity(original, unresolved=True)
        assert noted.reason == PLAN_MISSING
        assert noted.details.startswith(original.details)
        assert PLAN_IDENTITY_NOTE in noted.details
        assert "identity_unresolved:" in noted.details

    def test_resolved_identity_leaves_the_block_unchanged(self) -> None:
        from cw.stage_verification.impl_gates import note_plan_identity

        original = check_plan_present(None, _task())
        assert original is not None
        assert note_plan_identity(original, unresolved=False) is original

    def test_the_identity_note_skips_other_blocks(self) -> None:
        from cw.stage_verification.impl_gates import note_plan_identity

        other = ImplBlock(IMPL_FAILED, "boom")
        assert note_plan_identity(other, unresolved=True) is other


class TestMeasureInstalledScope:
    """The recovery proof's measurement (#4042): the real published script."""

    _TOUCHED = ("src/a.py", "src/b.py")
    _STRICT = "[tool.cw.scope_conformance]\nabs_floor = 0\nratio = 1.0\n"

    @pytest.fixture
    def installed(self) -> Path:
        script = Path.home() / ".claude" / "scripts" / _gates_module.SCOPE_SCRIPT_NAME
        script.parent.mkdir(parents=True, exist_ok=True)
        real = _REPO_ROOT / ".claude" / "scripts" / script.name
        script.write_bytes(real.read_bytes())
        return script

    @pytest.fixture
    def tree(self, tmp_path: Path) -> Path:
        path = tmp_path / "tree"
        path.mkdir()
        return path

    def test_passes_within_the_shipped_allowance(
        self, installed: Path, tree: Path
    ) -> None:
        verdict = measure_installed_scope(_PLAN, self._TOUCHED, worktree=tree)

        assert installed.is_file()
        assert verdict == (False, ("src/b.py",))
        assert list(tree.iterdir()) == []

    def test_applies_the_worktree_thresholds(self, installed: Path, tree: Path) -> None:
        (tree / "pyproject.toml").write_text(self._STRICT, encoding="utf-8")

        verdict = measure_installed_scope(_PLAN, self._TOUCHED, worktree=tree)

        assert installed.is_file()
        assert verdict == (True, ("src/b.py",))

    def test_ignores_thresholds_above_the_scratch_directory(
        self,
        installed: Path,
        tree: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        (tmp_path / "pyproject.toml").write_text(self._STRICT, encoding="utf-8")
        monkeypatch.setattr("tempfile.tempdir", str(scratch))

        verdict = measure_installed_scope(_PLAN, self._TOUCHED, worktree=tree)

        assert installed.is_file()
        assert verdict is not None
        assert verdict.triggered is False

    def test_no_installed_script(self, tree: Path) -> None:
        assert measure_installed_scope(_PLAN, self._TOUCHED, worktree=tree) is None

    def test_a_differing_repo_local_copy(self, installed: Path, tree: Path) -> None:
        local = tree / ".claude" / "scripts" / installed.name
        local.parent.mkdir(parents=True)
        local.write_text("# cw-script-version: 4\nraise SystemExit(0)\n")

        assert measure_installed_scope(_PLAN, self._TOUCHED, worktree=tree) is None

    def test_a_plan_with_no_file_list(self, installed: Path, tree: Path) -> None:
        assert installed.is_file()
        assert measure_installed_scope("# Plan\n", self._TOUCHED, worktree=tree) is None

    @pytest.mark.parametrize(
        "body",
        [
            "print('not json')",
            'print(\'{"triggered": true, "extra_files": []}\')',
            "print('{\"triggered\": false}')",
            "raise SystemExit(3)",
        ],
        ids=["not-json", "exit-disagrees", "no-extras", "other-exit"],
    )
    def test_an_unusable_verdict(self, installed: Path, tree: Path, body: str) -> None:
        installed.write_text(f"# cw-script-version: 4\n{body}\n", encoding="utf-8")

        assert measure_installed_scope(_PLAN, self._TOUCHED, worktree=tree) is None

    def test_a_script_that_times_out(
        self, installed: Path, tree: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert installed.is_file()

        def _timeout(argv: list[str], **_kw: object) -> None:
            raise subprocess.TimeoutExpired(argv, 30)

        monkeypatch.setattr("cw.stage_verification.impl_gates.subprocess.run", _timeout)

        assert measure_installed_scope(_PLAN, self._TOUCHED, worktree=tree) is None
