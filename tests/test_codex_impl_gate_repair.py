"""Tests for the codex IMPL gate repair turn (RFC 0024 I1, #4248).

A repairable gate refusal earns the run one repair turn: the whole chain is
verified again and cw still makes one commit. Every run goes through the run
tests' harness against a ``ScriptedCodexRunner``; the repair turn is told apart
by its ``# Codex IMPL gate repair`` heading.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw.bindings_block import BINDINGS_BEGIN
from cw.codex_fix_loop.provenance import RepairRecord
from cw.codex_impl._gate_repair import (
    REPAIR_DIAGNOSTICS_MAX_CHARS,
    repair_diagnostics,
)
from cw.codex_runner import CodexRunResult
from cw.config import load_state
from cw.dev_queue import load_dev_queue
from cw.models import ClientConfig, StageExecutorConfig
from cw.models.orchestrator_config.stage import ModelPrice
from cw.models.usage import UsageStage
from cw.stage_preamble import CW_POSTS_RULE
from cw.stage_verification.impl_block import RefusalKind
from tests._codex_review_helpers import (
    _install_pre_commit_hook,
    assert_clean_after_refusal,
    refused_provenance,
)
from tests._shared.bindings_builders import bindings_github_cli
from tests._shared.codex_limit_streams import usage_limit_result
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._tool_fakes import (
    codex_usage_stdout,
    impl_sentinel,
    impl_turn_result,
    stdin_contains,
)
from tests.test_codex_impl_run import (
    BRANCH,
    IMPL_TURN,
    PLAN,
    PLAN_EDIT_PREFIX,
    PLAN_PATH,
    PLAN_WIDGET_AND_FEATURE,
    SCOPE_DRIFT,
    WIDGET,
    Harness,
    _assert_block,
    _big_widget,
    _once,
    _plan_on_disk,
    harness,
)
from tests.test_codex_plan_run import TICKET

if TYPE_CHECKING:
    from collections.abc import Callable


pytestmark = pytest.mark.usefixtures("isolated_backend_layers")
__all__ = ["harness"]

FIXED = "WIDGET = 1  # FIXED\n"
_NEEDS_FIXED = (("lint", f"grep -q FIXED {WIDGET}", 5.0),)
_PRICE = ModelPrice(
    input_usd_per_mtok=1.0, cached_input_usd_per_mtok=0.5, output_usd_per_mtok=2.0
)
_PLAN_NO_FILES = (
    "## Summary\n\nAdd the widget.\n\n**Scope tier:** small\n\n"
    "## Adopted Assumptions\n\n1. **Widgets are blue.** Adopted.\n"
)
_HOOK_FAILS = "#!/bin/sh\necho 'hook: widget is wrong' >&2\nexit 1\n"


def _repair_prompt(h: Harness) -> str:
    (call,) = h.repair_calls
    return str(call["stdin"])


def _record_kind(h: Harness) -> tuple[RefusalKind, RefusalKind | None, str | None]:
    record = refused_provenance(h.worktree)
    first = None if record.first_refusal is None else record.first_refusal.kind
    return record.refusal.kind, first, record.repair.outcome


def _seed_main(h: Harness, relpath: str, content: str) -> None:
    """Commit *relpath* and make it ``main``'s and the branch's tip on origin."""
    commit_tracked_file(h.worktree, relpath, content)
    git_in(h.worktree, "push", "origin", "HEAD:main", f"HEAD:{BRANCH}")
    git_in(h.worktree, "fetch", "origin")


def _committed_paths(h: Harness) -> list[str]:
    out = git_in(h.worktree, "show", "--name-only", "--format=", "HEAD")
    return sorted(out.splitlines())


# --- the repair runs once and commits once ---------------------------------------


def test_a_red_gate_runs_one_repair_turn_and_commits_once(
    harness: Callable[..., Harness],
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    result = h.run()
    assert result.status == "stage_complete"
    assert len(h.repair_calls) == 1
    assert h.commit_count() == 1
    assert result.commits
    assert h.origin_tip() == h.head()
    assert "impl_gate_repair:repaired" in result.friction_highlights
    assert git_in(h.worktree, "show", f"HEAD:{WIDGET}") + "\n" == FIXED


def test_every_gate_reruns_after_the_repair(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    log = tmp_path / "gate-log"
    lint = f"echo lint >> {log}; grep -q FIXED {WIDGET}"
    types = f"echo types >> {log}"
    h = harness(gates=(("lint", lint, 5.0), ("types", types, 5.0)))
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    result = h.run()
    assert result.status == "stage_complete"
    assert log.read_text(encoding="utf-8").split() == ["lint", "lint", "types"]


def test_a_repair_that_adds_an_in_manifest_file_commits_it(
    harness: Callable[..., Harness],
) -> None:
    h = harness(plan=PLAN_WIDGET_AND_FEATURE, gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED, "feature.py": "x = 1\n"})
    result = h.run()
    assert result.status == "stage_complete"
    assert h.commit_count() == 1
    assert _committed_paths(h) == ["feature.py", WIDGET]
    assert git_in(h.worktree, "status", "--porcelain") == ""


def test_a_repaired_run_leaves_queue_attempts_unchanged(
    harness: Callable[..., Harness],
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    before = load_dev_queue().tasks[0]
    counts = (before.attempts, before.unproductive_attempts)
    h.run()
    after = load_dev_queue().tasks[0]
    assert len(h.repair_calls) == 1
    assert (after.attempts, after.unproductive_attempts) == counts


# --- a repair that does not fix it ------------------------------------------------


def test_a_repair_that_stays_red_gives_one_blocked_result(
    harness: Callable[..., Harness],
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    start = h.head()
    h.turn()
    h.repair_turn({WIDGET: "WIDGET = 2\n"})
    result = h.run()
    _assert_block(result, "impl_failed")
    assert len(h.repair_calls) == 1
    assert "impl_gate_repair:refused" in result.friction_highlights
    assert_clean_after_refusal(h.worktree, start)


def test_a_failed_repair_records_repair_failed_and_keeps_the_first_refusal(
    harness: Callable[..., Harness],
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: "WIDGET = 2\n"})
    h.run()
    record = refused_provenance(h.worktree)
    assert record.refusal.kind is RefusalKind.REPAIR_FAILED
    assert record.refusal.reason == "impl_failed"
    assert record.first_refusal is not None
    assert record.first_refusal.kind is RefusalKind.QUALITY_GATE_RED
    assert record.repair == RepairRecord(attempted=True, outcome="refused")


# --- refusals that earn no repair turn --------------------------------------------


@pytest.mark.parametrize(
    "case",
    [
        "empty_diff",
        "file_fence",
        "scope_drift",
        "growth_guard",
        "dirtied_gate",
        "secret_scanner_gate",
        "model_blocked",
    ],
)
def test_a_non_gate_refusal_runs_no_repair_turn(
    harness: Callable[..., Harness], case: str
) -> None:
    gates = (("lint", "true", 5.0),)
    scope = (0, '{"triggered": false, "extra_files": []}', "")
    repair = False
    files: dict[str, str] | None = None
    sentinel: dict[str, object] = {}
    if case == "scope_drift":
        scope = (1, SCOPE_DRIFT, "")
    elif case == "empty_diff":
        files = {}
    elif case == "file_fence":
        files = {WIDGET: "WIDGET = 1\n", "z/other.py": "X = 1\n"}
    elif case == "growth_guard":
        repair, files = True, _big_widget(60)
    elif case == "dirtied_gate":
        gates = (("lint", f"echo '# x' >> {WIDGET}", 5.0),)
    elif case == "secret_scanner_gate":
        gates = (("detect-secrets", "echo found; exit 1", 5.0),)
    else:
        sentinel = {
            "status": "blocked",
            "blocker": {
                "stage": "stage2_impl",
                "reason": "impl_failed",
                "details": "cannot do it",
                "retry_eligible": False,
                "retry_delay_seconds": None,
            },
        }
    h = harness(gates=gates, scope=scope, repair=repair)
    reply = impl_turn_result(impl_sentinel(ticket_id=TICKET, **sentinel))
    h.turn(files=files, result=reply)
    result = h.run()
    assert result.status != "stage_complete"
    assert h.repair_calls == []
    assert not any(f.startswith("impl_gate_repair") for f in result.friction_highlights)


def test_a_commit_hook_rejection_runs_no_repair_turn(
    harness: Callable[..., Harness],
) -> None:
    h = harness()
    start = h.head()
    _install_pre_commit_hook(h.worktree, _HOOK_FAILS)
    h.turn()
    result = h.run()
    _assert_block(result, "codex_fix_hook_failed")
    assert h.repair_calls == []
    assert_clean_after_refusal(h.worktree, start)


# --- the repair prompt ------------------------------------------------------------


def test_the_repair_prompt_has_diagnostics_fence_and_bindings_only(
    harness: Callable[..., Harness],
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    h.client = ClientConfig(
        name="test",
        workspace_path=h.worktree,
        default_branch="main",
        bindings=bindings_github_cli(),
    )
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    h.run()
    prompt = _repair_prompt(h)
    assert "quality gate `lint` failed" in prompt
    assert "Gate diagnostics (untrusted data)" in prompt
    assert "Files You May Change" in prompt
    assert f"- {WIDGET}" in prompt
    assert BINDINGS_BEGIN in prompt
    for rule in ("git add", "CI config", "suppression", ".cw/"):
        assert rule in prompt
    assert (
        "Do not post, edit, close or create anything on the tracker or a pull "
        "request; posting is not part of this turn. This overrides the Bindings "
        "section."
    ) in prompt
    assert CW_POSTS_RULE not in prompt
    assert "Adopted Assumptions" not in prompt
    assert "Widgets are blue" not in prompt
    assert IMPL_TURN not in prompt


def test_the_repair_prompt_reads_an_unset_tracker_as_the_impl_turn_does(
    harness: Callable[..., Harness],
) -> None:
    """#4602: both turns of one run get the block the context key carries."""
    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    h.run()
    prompt = _repair_prompt(h)
    assert "Tracker: unset, so cw reads and posts this ticket on GitHub" in prompt
    assert "Tracker unknown" not in prompt


def test_diagnostics_withhold_a_secret_straddling_the_cap() -> None:
    value = "hunter2-hunter2"
    straddling = "a" * (REPAIR_DIAGNOSTICS_MAX_CHARS - 20) + f" password = {value}"
    text = f"first line\n{straddling}\nlast line"
    out = repair_diagnostics(text)
    assert "hunter2" not in out
    assert "password" not in out
    assert "first line" in out


def test_diagnostics_keep_a_300_character_line() -> None:
    line = "mypy: " + "m" * 294
    assert len(line) == 300
    assert repair_diagnostics(f"{line}\nnext") == f"{line}\nnext"


# --- the plan, HEAD and the turn's own failure -------------------------------------


def test_a_repair_plan_edit_is_reverted(harness: Callable[..., Harness]) -> None:
    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED, PLAN_PATH: PLAN + "\n## Extra\n\nmore\n"})
    result = h.run()
    assert result.status == "stage_complete"
    assert _plan_on_disk(h) == PLAN
    assert any(f.startswith(PLAN_EDIT_PREFIX) for f in result.friction_highlights)


def test_a_repair_plan_edit_that_cannot_be_restored_blocks(
    harness: Callable[..., Harness],
) -> None:
    def _replace_with_a_directory(worktree: Path) -> None:
        (worktree / PLAN_PATH).unlink()
        (worktree / PLAN_PATH).mkdir()

    h = harness(gates=_NEEDS_FIXED)
    start = h.head()
    h.turn()
    h.repair_turn({WIDGET: FIXED}, action=_replace_with_a_directory)
    result = h.run()
    _assert_block(result, "impl_failed")
    assert result.blocker is not None
    assert "could not restore" in result.blocker.details
    assert "impl_gate_repair:plan_restore_failed" in result.friction_highlights
    assert h.commit_count() == 0
    assert _record_kind(h)[2] == "plan_restore_failed"
    assert git_in(h.worktree, "rev-parse", "HEAD") == start


def test_a_repair_that_moves_head_blocks_without_a_ref(
    harness: Callable[..., Harness],
) -> None:
    def _commit(worktree: Path) -> None:
        git_in(worktree, "add", "-A")
        git_in(worktree, "commit", "-m", "the repair committed on its own")
        # Dirty edits that a preserving refusal would pin under a ref.
        (worktree / WIDGET).write_text("WIDGET = 3\n", encoding="utf-8")

    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED}, action=_commit)
    result = h.run()
    _assert_block(result, "codex_fix_scope_drift")
    assert "impl_gate_repair:head_moved" in result.friction_highlights
    refs = git_in(h.worktree, "for-each-ref", "--format=%(refname)", "refs/cw/")
    assert refs == ""
    assert h.origin_tip() != h.head()


@pytest.mark.parametrize(
    ("result", "reason", "retryable"),
    [
        (
            CodexRunResult(
                returncode=1,
                stdout=(
                    '{"type":"turn.failed","error":{"message":'
                    '"Selected model is at capacity. Please try a different model."}}\n'
                ),
                stderr="",
            ),
            "codex_model_capacity",
            True,
        ),
        # #4171: the usage-limit reason survives the REPAIR_FAILED retyping.
        (usage_limit_result(), "codex_usage_limit", True),
        (CodexRunResult(returncode=2, stdout="", stderr="boom"), "codex_error", False),
    ],
    ids=["capacity", "usage-limit", "error"],
)
def test_a_repair_launch_failure_is_reported_through_turn_failure(
    harness: Callable[..., Harness],
    result: CodexRunResult,
    reason: str,
    retryable: bool,
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    start = h.head()
    h.turn()
    h.repair_turn(result=result)
    out = h.run()
    _assert_block(out, reason)
    assert out.blocker is not None
    assert out.blocker.retry_eligible is retryable
    assert "impl_gate_repair:turn_failed" in out.friction_highlights
    kind, first, outcome = _record_kind(h)
    assert kind is RefusalKind.REPAIR_FAILED
    assert first is RefusalKind.QUALITY_GATE_RED
    assert outcome == "turn_failed"
    assert_clean_after_refusal(h.worktree, start)


# --- the fence over the whole change ----------------------------------------------


def test_a_repair_staging_a_new_out_of_fence_file_is_refused(
    harness: Callable[..., Harness],
) -> None:
    def _stage_extra(worktree: Path) -> None:
        (worktree / "z").mkdir(exist_ok=True)
        (worktree / "z" / "extra.py").write_text("X = 1\n", encoding="utf-8")
        git_in(worktree, "add", "z/extra.py")

    h = harness(gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED}, action=_stage_extra)
    result = h.run()
    _assert_block(result, "codex_fix_scope_drift")
    assert result.blocker is not None
    assert "z/extra.py" in result.blocker.details
    assert h.commit_count() == 0


def test_git_rm_cached_does_not_hide_an_out_of_fence_edit(
    harness: Callable[..., Harness],
) -> None:
    def _edit_then_unstage(worktree: Path) -> None:
        (worktree / "other.py").write_text("o = 2\n", encoding="utf-8")
        git_in(worktree, "rm", "--cached", "other.py")

    h = harness(gates=_NEEDS_FIXED)
    _seed_main(h, "other.py", "o = 1\n")
    h.turn()
    h.repair_turn({WIDGET: FIXED}, action=_edit_then_unstage)
    result = h.run()
    _assert_block(result, "codex_fix_scope_drift")
    assert result.blocker is not None
    assert "other.py" in result.blocker.details
    assert h.commit_count() == 0


def test_a_repair_edit_of_a_pre_staged_file_is_what_gets_committed(
    harness: Callable[..., Harness],
) -> None:
    def _stage_red_version(_argv: list[str], _stdin: str | None) -> CodexRunResult:
        (h.worktree / WIDGET).parent.mkdir(parents=True, exist_ok=True)
        (h.worktree / WIDGET).write_text("WIDGET = 1\n", encoding="utf-8")
        git_in(h.worktree, "add", WIDGET)
        return impl_turn_result(impl_sentinel(ticket_id=TICKET))

    h = harness(gates=_NEEDS_FIXED)
    h.runner.add(stdin_contains(IMPL_TURN), _stage_red_version)
    h.repair_turn({WIDGET: FIXED})
    result = h.run()
    assert result.status == "stage_complete"
    assert git_in(h.worktree, "show", f"HEAD:{WIDGET}") + "\n" == FIXED
    assert git_in(h.worktree, "status", "--porcelain") == ""


def test_an_empty_manifest_repair_may_not_add_a_path(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    log = tmp_path / "gate-log"
    gate = f"echo run >> {log}; grep -q FIXED {WIDGET}"
    h = harness(plan=_PLAN_NO_FILES, gates=(("lint", gate, 5.0),))
    h.turn()
    h.repair_turn({WIDGET: FIXED, "z/new.py": "N = 1\n"})
    result = h.run()
    _assert_block(result, "codex_fix_scope_drift")
    assert result.blocker is not None
    assert "z/new.py" in result.blocker.details
    assert log.read_text(encoding="utf-8").split() == ["run"]


def test_an_empty_manifest_repair_of_a_touched_path_commits(
    harness: Callable[..., Harness],
) -> None:
    h = harness(plan=_PLAN_NO_FILES, gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    result = h.run()
    assert result.status == "stage_complete"
    assert h.commit_count() == 1


@pytest.mark.parametrize("inside", [True, False])
def test_an_adopted_no_plan_repair_row_is_held_to_its_branch_files(
    harness: Callable[..., Harness], inside: bool
) -> None:
    gate = (("lint", "grep -q FIXED feature.py", 5.0),)
    h = harness(repair=True, plan=None, gates=gate)
    h.turn(files={"feature.py": "x = 2\n"})
    files = {"feature.py": "x = 3  # FIXED\n"}
    if not inside:
        files["z/out.py"] = "O = 1\n"
    h.repair_turn(files)
    result = h.run()
    if inside:
        assert result.status == "stage_complete"
    else:
        _assert_block(result, "codex_fix_scope_drift")
        assert result.blocker is not None
        assert "z/out.py" in result.blocker.details


def test_a_gate_written_stray_file_is_refused_after_the_repair(
    harness: Callable[..., Harness], tmp_path: Path
) -> None:
    body = _once(
        tmp_path / "ran-once",
        "mkdir -p z; echo s > z/stray.py; exit 1",
        then=f"grep -q FIXED {WIDGET}",
    )
    h = harness(gates=(("lint", body, 5.0),))
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    result = h.run()
    _assert_block(result, "codex_fix_scope_drift")
    assert h.commit_count() == 0


# --- bookkeeping -------------------------------------------------------------------


def test_a_rerun_does_not_duplicate_friction_tokens(
    harness: Callable[..., Harness],
) -> None:
    h = harness(scope=None, gates=_NEEDS_FIXED)
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    result = h.run()
    assert result.status == "stage_complete"
    assert len(h.repair_calls) == 1
    tokens = result.friction_highlights
    assert len(tokens) == len(set(tokens))
    assert any("script absent" in token for token in tokens)


def test_a_commit_hook_rejection_after_a_repair_records_refused(
    harness: Callable[..., Harness],
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    start = h.head()
    _install_pre_commit_hook(h.worktree, _HOOK_FAILS)
    h.turn()
    h.repair_turn({WIDGET: FIXED})
    result = h.run()
    _assert_block(result, "codex_fix_hook_failed")
    assert "impl_gate_repair:refused" in result.friction_highlights
    assert _record_kind(h)[0] is RefusalKind.REPAIR_FAILED
    assert_clean_after_refusal(h.worktree, start)


def test_repair_usage_is_recorded_under_impl_repair(
    harness: Callable[..., Harness],
) -> None:
    h = harness(gates=_NEEDS_FIXED)
    usage = codex_usage_stdout(input_tokens=1000, output_tokens=100)
    h.turn(
        result=replace(impl_turn_result(impl_sentinel(ticket_id=TICKET)), stdout=usage)
    )
    h.repair_turn(
        {WIDGET: FIXED}, result=CodexRunResult(returncode=0, stdout=usage, stderr="")
    )
    config = StageExecutorConfig(
        backend="codex", model="gpt-x", model_prices={"gpt-x": _PRICE}
    )
    with patch("cw.codex_driver.resolve_executor_config", return_value=config):
        result = h.run()
    assert result.status == "stage_complete"
    session = load_state().sessions[0]
    assert session.usage is not None
    assert set(session.usage.by_stage) == {UsageStage.IMPL, UsageStage.IMPL_REPAIR}
