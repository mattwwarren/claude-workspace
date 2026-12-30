"""Tests for cw.stage_verification.impl_staleness: the staleness check (#3529).

The reason tests drive the repo's real ``check_impl_guard_staleness.py``
(installed under the per-test HOME); the exit-code dispositions use stubs.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.models import Stage, TicketTask
from cw.models.orchestrator_config.constants import HOOK_CONTEXT_RELATIVE_PATH
from cw.stage_verification.impl_block import IMPL_FAILED
from cw.stage_verification.impl_staleness import (
    CHECK_FAILED_FRICTION,
    MIN_SCRIPT_VERSION,
    SCRIPT_ABSENT_FRICTION,
    SCRIPT_NAME,
    Staleness,
    check_staleness,
    read_regressed_into_stage,
    regress_signal,
)
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.scope_grant_builders import install_real_guard_script
from tests._shared.secret_cut_cases import CUT_LEAK_MARKER, CUT_SECRET_CASES
from tests._shared.stop_hook_context import _write_hook_context_file

if TYPE_CHECKING:
    from collections.abc import Callable

_PRINT_VERDICT = "import json, sys\nprint(json.dumps({verdict}))\n"


@pytest.fixture
def repo(make_git_repo: Callable[..., Path]) -> Path:
    worktree = make_git_repo("staleness-wt")
    commit_tracked_file(worktree, "a.py")
    return worktree


def _stub(body: str, *, version: int = MIN_SCRIPT_VERSION) -> Path:
    script = Path.home() / ".claude" / "scripts" / SCRIPT_NAME
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(f"# cw-script-version: {version}\n{body}", encoding="utf-8")
    return script


def _check(repo: Path, *, signal: str = "") -> Staleness:
    return check_staleness(repo, signal=signal)


def _task(**updates: object) -> TicketTask:
    return TicketTask.model_validate(
        {"ticket_id": "T-1", "client": "test", "stage": Stage.IMPL, **updates}
    )


class TestCheckStalenessDispositions:
    def test_an_absent_script_is_friction_and_not_stale(self, repo: Path) -> None:
        result = _check(repo)
        assert result.stale is False
        assert result.block is None
        assert result.friction == (SCRIPT_ABSENT_FRICTION,)

    def test_an_absent_script_with_a_regress_signal_is_stale(self, repo: Path) -> None:
        result = _check(repo, signal="impl")
        assert result.stale is True
        assert result.block is None
        assert result.reasons == ("regressed_to_impl",)
        assert result.friction == (SCRIPT_ABSENT_FRICTION,)

    def test_exit_2_with_a_regress_signal_is_stale(self, repo: Path) -> None:
        _stub("import sys\nsys.exit(2)\n")
        result = _check(repo, signal="impl")
        assert result.stale is True
        assert result.block is None
        assert result.reasons == ("regressed_to_impl",)
        assert result.friction == (CHECK_FAILED_FRICTION,)

    def test_a_marker_below_the_minimum_is_the_headless_block(self, repo: Path) -> None:
        script = _stub("", version=MIN_SCRIPT_VERSION - 1)
        result = _check(repo)
        assert result.block is not None
        assert result.block.reason == IMPL_FAILED
        assert result.block.details == (
            "Pre-Stage Detector Guard: HEADLESS BLOCK — "
            f"check_impl_guard_staleness.py at {script} — missing/stale "
            "cw-script-version marker (need >= 3)"
        )

    def test_exit_2_is_friction_and_fails_open(self, repo: Path) -> None:
        _stub("import sys\nsys.exit(2)\n")
        result = _check(repo)
        assert result.stale is False
        assert result.block is None
        assert result.friction == (CHECK_FAILED_FRICTION,)

    def test_any_other_exit_blocks(self, repo: Path) -> None:
        _stub("import sys\nprint('boom', file=sys.stderr)\nsys.exit(5)\n")
        result = _check(repo)
        assert result.block is not None
        assert result.block.reason == IMPL_FAILED
        assert "exit 5" in result.block.details
        assert "boom" in result.block.details

    @pytest.mark.parametrize(("secret", "marker"), CUT_SECRET_CASES)
    def test_a_failing_exit_redacts_a_secret_straddling_the_cut(
        self, repo: Path, secret: str, marker: str
    ) -> None:
        _stub(f"import sys\nsys.stderr.write({secret!r})\nsys.exit(1)\n")
        result = _check(repo)
        assert result.block is not None
        assert CUT_LEAK_MARKER not in result.block.details
        assert marker in result.block.details

    def test_non_json_output_blocks(self, repo: Path) -> None:
        _stub("print('not json')\n")
        result = _check(repo)
        assert result.block is not None
        assert "without a valid verdict" in result.block.details

    def test_a_non_object_verdict_blocks(self, repo: Path) -> None:
        _stub("print('[1]')\n")
        result = _check(repo)
        assert result.block is not None

    def test_a_script_that_does_not_run_blocks(self, repo: Path) -> None:
        _stub("")
        real_run = subprocess.run

        def _run(argv: list[str], *args: Any, **kwargs: Any) -> Any:
            if argv[0] == sys.executable:
                message = "no exec"
                raise OSError(message)
            return real_run(argv, *args, **kwargs)

        with patch("cw.stage_verification.impl_staleness.subprocess.run", _run):
            result = _check(repo)
        assert result.block is not None
        assert "did not run" in result.block.details
        assert "no exec" in result.block.details

    def test_an_unreadable_head_date_blocks(self, repo: Path) -> None:
        _stub("")
        with patch(
            "cw.stage_verification.impl_staleness.git_output",
            side_effect=subprocess.CalledProcessError(128, "log"),
        ):
            result = _check(repo)
        assert result.block is not None
        assert "commit date" in result.block.details

    @pytest.mark.parametrize("value", ['"x"', "5", '{"regressed_to_impl": 1}'])
    def test_a_non_list_reasons_value_is_not_stale(
        self, repo: Path, value: str
    ) -> None:
        """The dict holds the real reason as a key: only a list may name one."""
        _stub(f"print('{{\"reasons\": {value}}}')\n")
        result = _check(repo)
        assert result.stale is False
        assert result.reasons == ()

    def test_only_a_regress_reason_makes_the_branch_stale(self, repo: Path) -> None:
        """A comment reason, as the older script printed it, counts for nothing."""
        reasons = ["stale_comment_after_head"]
        _stub(_PRINT_VERDICT.format(verdict={"stale": True, "reasons": reasons}))
        assert _check(repo) == Staleness()
        reasons.append("regressed_to_impl")
        _stub(_PRINT_VERDICT.format(verdict={"stale": True, "reasons": reasons}))
        assert _check(repo).reasons == ("regressed_to_impl",)


class TestCheckStalenessReasons:
    """The real script's verdict."""

    @pytest.fixture(autouse=True)
    def _real_script(self) -> None:
        install_real_guard_script("check_impl_guard_staleness.py")

    def test_no_signal_is_not_stale(self, repo: Path) -> None:
        assert _check(repo) == Staleness()

    def test_a_regress_signal_is_stale(self, repo: Path) -> None:
        result = _check(repo, signal="impl")
        assert result.stale is True
        assert result.reasons == ("regressed_to_impl",)


class TestReadRegressedIntoStage:
    def _write(self, worktree: Path, text: str) -> None:
        target = worktree / HOOK_CONTEXT_RELATIVE_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def test_a_missing_file_is_empty(self, repo: Path) -> None:
        assert read_regressed_into_stage(repo) == ""

    def test_malformed_json_is_empty(self, repo: Path) -> None:
        self._write(repo, "{not json")
        assert read_regressed_into_stage(repo) == ""

    def test_a_non_object_is_empty(self, repo: Path) -> None:
        self._write(repo, "[1, 2]")
        assert read_regressed_into_stage(repo) == ""

    def test_queue_metadata_that_is_not_an_object_is_empty(self, repo: Path) -> None:
        self._write(repo, json.dumps({"queue_metadata": "x"}))
        assert read_regressed_into_stage(repo) == ""

    def test_a_non_string_marker_is_empty(self, repo: Path) -> None:
        self._write(repo, json.dumps({"queue_metadata": {"regressed_into_stage": 3}}))
        assert read_regressed_into_stage(repo) == ""

    def test_a_marker_seeded_through_the_real_writer_is_read(self, repo: Path) -> None:
        task = _task(regressed_into_stage=Stage.IMPL)
        _write_hook_context_file(repo, task=task, ticket_id="T-1", client="test")
        assert read_regressed_into_stage(repo) == "impl"

    def test_a_null_marker_from_the_real_writer_is_empty(self, repo: Path) -> None:
        _write_hook_context_file(repo, task=_task(), ticket_id="T-1", client="test")
        assert read_regressed_into_stage(repo) == ""


class TestRegressSignal:
    def test_the_marker_wins(self, repo: Path) -> None:
        task = _task(regressed_into_stage=Stage.IMPL)
        _write_hook_context_file(repo, task=task, ticket_id="T-1", client="test")
        assert regress_signal(task, repo, merge_present=False) == "impl"

    def test_the_durable_field_counts_while_head_equals_it(self, repo: Path) -> None:
        head = git_in(repo, "rev-parse", "HEAD")
        task = _task(finalize_regress_branch_head=head)
        assert regress_signal(task, repo, merge_present=False) == "impl"

    def test_the_durable_field_is_dead_once_head_moved(self, repo: Path) -> None:
        old = git_in(repo, "rev-parse", "HEAD")
        commit_tracked_file(repo, "b.py")
        task = _task(finalize_regress_branch_head=old)
        assert regress_signal(task, repo, merge_present=False) == ""

    def test_the_durable_field_counts_with_a_merge_present(self, repo: Path) -> None:
        old = git_in(repo, "rev-parse", "HEAD")
        commit_tracked_file(repo, "b.py")
        task = _task(finalize_regress_branch_head=old)
        assert regress_signal(task, repo, merge_present=True) == "impl"

    def test_an_unmeasurable_head_fails_closed(self, repo: Path) -> None:
        task = _task(finalize_regress_branch_head="a" * 40)
        with patch(
            "cw.stage_verification.impl_staleness.current_head_sha", return_value=None
        ):
            assert regress_signal(task, repo, merge_present=False) == "impl"

    def test_no_field_and_no_marker_is_empty(self, repo: Path) -> None:
        assert regress_signal(_task(), repo, merge_present=False) == ""
