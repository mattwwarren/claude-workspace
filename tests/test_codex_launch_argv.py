"""Every codex stage launch inherits the developer's configuration (#4594).

One table row per function that builds a codex turn's argv. Each row's driver
calls the production function with a :class:`FakeCodexRunner` while the
developer's codex configuration declares an MCP server, and the recorded argv
must carry no MCP, app, sandbox or approval override. The inventory tests below
make a launch that bypasses the shared builder fail.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

import pytest

from cw.codex_finalize._run import _Run as _FinalizeRun
from cw.codex_fix_loop import run_review_with_fix_loop
from cw.codex_impl._run import _Run as _ImplRun
from cw.codex_plan._run import _McpTarget
from cw.codex_plan._run import _Run as _PlanRun
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import SessionRound, _prepare_review_pass
from cw.codex_review._engine_aggregate import run_codex_aggregator
from cw.codex_review._engine_turn import run_codex_engine_turn
from cw.codex_review._role_persist import StreamKeepingRunner
from cw.codex_review._roles import run_codex_roles
from cw.codex_review._session_round import run_session_round
from cw.codex_runner import FakeCodexRunner
from cw.models.orchestrator_config.constants import CODEX_BACKEND
from tests._backend_mcp_helpers import codex_tracker_client, stage_mcp_config
from tests._codex_review_helpers import (
    TEST_OWNER,
    _doc_json,
    _is_fix_argv,
    _task,
    guard_repo,
)
from tests._launch_site_scan import (
    SRC,
    enclosing_function,
    parse_module,
    scan_launch_sites,
)
from tests.test_codex_fix_loop import _MF_DOC, _worktree

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


@dataclass(frozen=True)
class _Launch:
    """What a driver needs: the fake runner, where to run, and the two pins."""

    runner: FakeCodexRunner
    tmp_path: Path
    make_git_repo: Callable[..., Path]
    model: str | None
    effort: str | None

    def scratch(self) -> Path:
        path = self.tmp_path / "scratch"
        path.mkdir()
        return path


def _plan(launch: _Launch) -> None:
    run = _PlanRun(
        runner=launch.runner,
        task=_task(),
        client=codex_tracker_client(launch.tmp_path, {"codex": "linear"}),
        worktree=guard_repo(launch.tmp_path),
        sid="s-launch-plan",
        sess_name="launch",
        model=launch.model,
        reasoning_effort=launch.effort,
    )
    run.turn("prompt", _McpTarget(server="linear"))


def _impl(launch: _Launch) -> None:
    run = _ImplRun(
        runner=launch.runner,
        task=_task(),
        client=codex_tracker_client(launch.tmp_path),
        worktree=guard_repo(launch.tmp_path),
        sid="s-launch-impl",
        sess_name="launch",
        model=launch.model,
        reasoning_effort=launch.effort,
    )
    run.turn("prompt", launch.scratch())


def _finalize(launch: _Launch) -> None:
    run = _FinalizeRun(
        runner=launch.runner,
        task=_task(),
        client=codex_tracker_client(launch.tmp_path),
        worktree=guard_repo(launch.tmp_path),
        sid="s-launch-finalize",
        sess_name="launch",
        model=launch.model,
        reasoning_effort=launch.effort,
    )
    run.turn("prompt", launch.scratch())


def _role(launch: _Launch) -> None:
    run_codex_roles(
        runner=launch.runner,
        worktree=guard_repo(launch.tmp_path),
        owner=TEST_OWNER,
        roles=["Code Quality Reviewer"],
        prompts_by_role={"Code Quality Reviewer": "prompt"},
        model=launch.model,
        reasoning_effort=launch.effort,
        wall_clock_budget_seconds=None,
        session_id="s-launch-role",
    )


def _engine_turn(launch: _Launch) -> None:
    failure = run_codex_engine_turn(
        session_round=SessionRound(
            codex_tracker_client(launch.tmp_path), _task(), TurnLog()
        ),
        reviewed_sha="ab" * 20,
        round_id="round-1",
        skill="repo-review",
        runner=StreamKeepingRunner(launch.runner),
        worktree=guard_repo(launch.tmp_path),
        skill_md=launch.tmp_path / "SKILL.md",
        args_line="args",
        delta_instructions="",
        model=launch.model,
        reasoning_effort=launch.effort,
        timeout_seconds=None,
        owner=TEST_OWNER,
    )
    assert failure is None


def _aggregator(launch: _Launch) -> None:
    run_codex_aggregator(
        runner=launch.runner,
        worktree=guard_repo(launch.tmp_path),
        head_sha="ab" * 20,
        aggregation_prompt="combine",
        role_documents=(("security", _doc_json(role="security")),),
        summary_path=launch.tmp_path / "summary.json",
        model=launch.model,
        reasoning_effort=launch.effort,
        timeout_seconds=None,
        max_prompt_chars=None,
        owner=TEST_OWNER,
    )


def _session_round(launch: _Launch) -> None:
    worktree = _worktree(launch.make_git_repo, "wt-launch-session")
    task = _task()
    run_session_round(
        _prepare_review_pass(
            task, worktree, "main", config_branch="main", session_round=True
        ),
        session_round=SessionRound(
            client=codex_tracker_client(launch.tmp_path), task=task, posts=TurnLog()
        ),
        runner=launch.runner,
        worktree=worktree,
        model=launch.model,
        reasoning_effort=launch.effort,
        wall_clock_budget_seconds=None,
        session_id="s-launch-session",
        max_prompt_chars=None,
        owner=TEST_OWNER,
    )


def _fix(launch: _Launch) -> None:
    run_review_with_fix_loop(
        runner=launch.runner,
        task=_task(),
        worktree=_worktree(launch.make_git_repo, "wt-launch-fix"),
        default_branch="main",
        base_branch="main",
        model=launch.model,
        reasoning_effort=launch.effort,
        wall_clock_budget_seconds=None,
        session_id="s-launch-fix",
        fix_loop_enabled=True,
    )


_FIX_SITE: Final = ("codex_fix_loop/commit.py", "_run_fix_and_commit")

#: (file, function building the argv) -> the driver that reaches it.
_CALLERS: Final[dict[tuple[str, str], Callable[[_Launch], None]]] = {
    ("codex_plan/_run.py", "turn"): _plan,
    ("codex_impl/_run.py", "turn"): _impl,
    ("codex_finalize/_run.py", "turn"): _finalize,
    ("codex_review/_roles.py", "_run_codex_role"): _role,
    ("codex_review/_engine_turn.py", "run_codex_engine_turn"): _engine_turn,
    ("codex_review/_engine_aggregate.py", "_run_turn"): _aggregator,
    ("codex_review/_session_round.py", "_run_turn"): _session_round,
    _FIX_SITE: _fix,
}

#: Callers of a builder that launch no turn of their own.
_NOT_LAUNCHES: Final = {
    # The fix wrapper calls the shared builder; its caller is the launch.
    ("codex_fix_loop/commit.py", "_build_fix_codex_argv"),
    # Records the argv of an already failed turn in the diagnostics bundle.
    ("codex_fix_loop/park.py", "_park_fix_failure"),
}
_BUILDERS: Final = frozenset({"build_codex_exec_argv", "_build_fix_codex_argv"})


def _launched(
    site: tuple[str, str],
    tmp_path: Path,
    make_git_repo: Callable[..., Path],
    *,
    model: str | None = None,
    effort: str | None = None,
) -> list[list[str]]:
    """Every argv *site*'s driver launched (the fix row keeps only fix turns)."""
    runner = FakeCodexRunner(
        output_file_content=_MF_DOC if site == _FIX_SITE else _doc_json()
    )
    _CALLERS[site](_Launch(runner, tmp_path, make_git_repo, model, effort))
    argvs: list[list[str]] = []
    for call in runner.calls:
        argv = call["argv"]
        assert isinstance(argv, list)
        argvs.append([str(arg) for arg in argv])
    if site == _FIX_SITE:
        argvs = [argv for argv in argvs if _is_fix_argv(argv)]
    assert argvs, f"{site} launched no turn"
    return argvs


@pytest.fixture
def _declared_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The developer's codex configuration declares the ``linear`` server."""
    stage_mcp_config(monkeypatch, tmp_path, CODEX_BACKEND, "enabled")


_SITES = pytest.mark.parametrize("site", _CALLERS, ids="::".join)


@_SITES
@pytest.mark.usefixtures("_declared_mcp")
def test_an_unpinned_launch_overrides_no_user_configuration(
    site: tuple[str, str], tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    for argv in _launched(site, tmp_path, make_git_repo):
        overrides = [
            arg
            for arg in argv
            if arg.startswith(("mcp_servers.", "apps.", "approval_policy="))
            or "enabled_tools" in arg
        ]
        assert overrides == []
        assert "--ignore-user-config" not in argv
        assert "--sandbox" not in argv
        assert "-m" not in argv
        assert "-c" not in argv
        assert not any("model_reasoning_effort" in arg for arg in argv)


@_SITES
@pytest.mark.usefixtures("_declared_mcp")
def test_a_pinned_launch_carries_the_model_and_the_effort(
    site: tuple[str, str], tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    argvs = _launched(site, tmp_path, make_git_repo, model="gpt-x", effort="high")
    for argv in argvs:
        assert argv[argv.index("-m") + 1] == "gpt-x"
        settings = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"]
        assert settings == ["model_reasoning_effort=high"]


# --- inventory: a launch that bypasses the builder fails here -----------------


def _calls_to(names: frozenset[str]) -> set[tuple[str, str]]:
    """Every ``(file, enclosing function)`` under ``src/cw`` calling one of *names*."""
    found: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        tree, parents = parse_module(path)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else None
            if isinstance(func, ast.Name):
                name = func.id
            if name in names:
                site = path.relative_to(SRC).as_posix()
                found.add((site, enclosing_function(node, parents)))
    return found


def _holds_exec_literal(site: tuple[str, str]) -> bool:
    file, function = site
    tree, parents = parse_module(SRC / file)
    return any(
        isinstance(node, ast.Constant)
        and node.value == "exec"
        and enclosing_function(node, parents) == function
        for node in ast.walk(tree)
    )


def test_only_the_shared_builder_and_the_courier_spell_codex_exec() -> None:
    assert {site for site in scan_launch_sites() if _holds_exec_literal(site)} == {
        ("codex_runner.py", "build_codex_exec_argv"),
        # The tracker courier keeps its own narrowed argv.
        ("tracker_io/_argv.py", "build_tracker_io_argv"),
        # The policy validator compares an argv prefix; it launches nothing.
        ("codex_review/_const.py", "_inherits_exec_policy"),
    }


def test_every_caller_of_the_builder_is_driven_above() -> None:
    assert _calls_to(_BUILDERS) - _NOT_LAUNCHES == set(_CALLERS)


def test_the_exclusions_still_exist() -> None:
    assert _calls_to(_BUILDERS) >= _NOT_LAUNCHES


def test_tool_narrowing_is_consulted_only_by_the_tracker_courier() -> None:
    """RFC 0028 D-11: the enum's own module and the declarations aside."""
    declared = {"models/capabilities.py", "executor/_capabilities.py"}
    users: set[str] = set()
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC).as_posix()
        tree, _parents = parse_module(path)
        for node in ast.walk(tree):
            if (isinstance(node, ast.Name) and node.id == "ToolNarrowing") or (
                isinstance(node, ast.Attribute)
                and node.attr in {"ToolNarrowing", "tool_narrowing"}
            ):
                users.add(relative)
    strays = {
        user
        for user in users
        if user not in declared and not user.startswith("tracker_io/")
    }
    assert strays == set()
    assert any(user.startswith("tracker_io/") for user in users)
