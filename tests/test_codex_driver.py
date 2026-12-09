"""Tests for cw.codex_driver — the ``cw codex run`` subprocess entry point (#2386).

RFC 0014 S1 / ADR-0018: a detached ``cw codex run`` subprocess replaces the
in-process daemon thread (``cw.codex_background``) for the codex review stage.
This module owns the driver's testable core, ``run_codex_review_stage``, which
re-derives the session/task/client/executor-config the thread path used to
receive via Python closure, then calls
``cw.codex_background._run_codex_review_and_complete`` directly — the same
payload the thread path produces for the same inputs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

import cw.codex_driver as driver
from cw.auto_dev_result import AutoDevResult
from cw.blocked_result import make_blocked
from cw.codex_driver import (
    STAGE_FINALIZE,
    STAGE_IMPL,
    STAGE_PLAN,
    STAGE_REVIEW,
    run_codex_finalize_stage,
    run_codex_impl_stage,
    run_codex_plan_stage,
    run_codex_review_stage,
)
from cw.codex_fix_loop.commit import _build_fix_codex_argv
from cw.codex_review import CODEX_MUST_FIX_FINDINGS, CODEX_REVIEW_UNPARSEABLE
from cw.codex_runner import FakeCodexRunner
from cw.codex_usage import RecordingRunner
from cw.config import load_state, save_state
from cw.exceptions import CwError
from cw.models import (
    CODEX_BACKEND,
    ClientConfig,
    CwState,
    DevQueueStore,
    LaneConfig,
    LastResultSource,
    QueueItemStatus,
    ReasoningEffort,
    SandboxMode,
    SessionStatus,
    Stage,
    StageExecutorConfig,
    StagePipelineConfig,
    TicketTask,
)
from cw.models.orchestrator_config.stage import ModelPrice
from cw.models.usage import UsageStage, UsageState
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._codex_review_helpers import seed_codex_stage_run
from tests._shared.git_repos import git_in
from tests._shared.session_seeding import _make_daemon_session
from tests._shared.stop_hook_context import _write_global_toggle
from tests._tool_fakes import codex_usage_stdout

if TYPE_CHECKING:
    from collections.abc import Callable


_FIX_LOOP_LANE = "mf-lane"


def _reviewer_doc(findings: list[dict[str, object]] | None = None) -> str:
    return json.dumps(
        {
            "reviewer_role": "Code Quality Reviewer",
            "status": "ok",
            "detail": "reviewed; no issues found.",
            "findings": findings or [],
        }
    )


def _finding(
    *, severity: str, file: str, line: int, evidence: str
) -> dict[str, object]:
    return {
        "severity": severity,
        "file": file,
        "line_start": line,
        "line_end": line,
        "summary": "Issue here",
        "consequence": "It matters",
        "suggested_fix": "Fix it",
        "evidence": evidence,
        "confidence": "HIGH",
    }


def _worktree_with_change(
    make_worktree_with_change: Callable[..., Path], name: str
) -> Path:
    """A repo on ``feature`` pushed to a bare origin, with ``new.py`` committed."""
    return make_worktree_with_change(name, filename="new.py", content="def broken():\n")


def _persisted_result() -> AutoDevResult:
    session = load_state().sessions[0]
    assert session.status is SessionStatus.COMPLETED
    assert session.last_result_source is LastResultSource.EXECUTOR_DIRECT
    return AutoDevResult.model_validate(session.last_result)


def _seed_client(
    *,
    tmp_config_dir: Path,
    worktree: Path,
    client: ClientConfig,
    ticket_id: str = "T-1",
    session_id: str = "sess-1",
) -> None:
    """Seed Session + RUNNING row for an in-memory *client* (patched get_client).

    The on-disk ``clients.yaml`` still names the client so any config lookup
    beyond ``cw.codex_driver.get_client`` resolves; the lane/pipeline shape
    the review path needs comes from *client* via the patch.
    """
    del tmp_config_dir
    seed_codex_stage_run(
        worktree=worktree,
        client_name=client.name,
        ticket_id=ticket_id,
        session_id=session_id,
        lane=client.lanes[0].name if client.lanes else None,
    )


def _fix_loop_client(worktree: Path, *, lane_flag: bool | None = True) -> ClientConfig:
    return ClientConfig(
        name="test",
        workspace_path=worktree,
        default_branch="main",
        lanes=[LaneConfig(name=_FIX_LOOP_LANE, codex_fix_loop_enabled=lane_flag)],
        # #2633: resolve_operator_login returns this override, so a fix-loop
        # run never reaches cached_gh_login's real `gh api user`.
        operator_github_login="operator-login",
    )


def _workspace_write_calls(runner: FakeCodexRunner) -> list[list[str]]:
    """Runner calls whose argv carries ``workspace-write`` (the fix pass sandbox)."""
    return [
        argv
        for call in runner.calls
        if isinstance(argv := call["argv"], list) and "workspace-write" in argv
    ]


def _run_stage(runner: FakeCodexRunner) -> None:
    run_codex_review_stage(
        ticket_id="T-1",
        session_id="sess-1",
        wall_clock_budget_seconds=None,
        runner=runner,
    )


def test_run_codex_review_stage_completes_session_via_door_with_fake_runner(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """The driver's core reproduces the thread path's completion payload.

    Every role returns a clean document → stage_complete, the non-blocking
    verdict is posted, and — with no lane override the fix loop resolves to
    the global default (off) — the comment states that as "disabled" (#1705).
    Ported from ``test_codex_executor.py`` when CodexExecutor stopped running
    the review in-process (#2388).
    """
    worktree = _worktree_with_change(make_worktree_with_change, "wt-driver-clean")
    seed_codex_stage_run(worktree=worktree)
    runner = FakeCodexRunner(returncode=0, output_file_content=_reviewer_doc())

    with patch("cw.codex_background._post_daemon_verdict_comment") as post_mock:
        _run_stage(runner)

    result = _persisted_result()
    assert result.status == "stage_complete"
    assert result.stage_reached == "stage3_review"
    assert result.health.recommendation == "PROCEED"
    assert result.review.must_fix_initial == 0
    assert result.review.should_fix == 0
    assert result.review.fix_cycles_used == 0
    # Every selected role is fed its prompt over stdin.
    assert all(call["stdin"] for call in runner.calls)
    # -1 for the filesystem-capability probe call (#1709) on a cold cache.
    assert result.review.agents_run == len(runner.calls) - 1
    post_mock.assert_called_once()
    assert post_mock.call_args.args[0] == "T-1"
    body = post_mock.call_args.args[1]
    assert "Non-blocking" in body
    assert "disabled" in body.lower()


def test_review_stage_records_each_role_turn_and_skips_the_capability_probe(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """#3063: role turns record as REVIEW_ROLE; the ``--json``-less probe is skipped."""
    worktree = _worktree_with_change(make_worktree_with_change, "wt-driver-usage")
    seed_codex_stage_run(worktree=worktree)
    runner = FakeCodexRunner(
        returncode=0,
        output_file_content=_reviewer_doc(),
        stdout=codex_usage_stdout(input_tokens=1000, output_tokens=100),
    )

    with patch("cw.codex_background._post_daemon_verdict_comment"):
        _run_stage(runner)

    session = load_state().sessions[0]
    assert session.usage is not None
    assert session.usage.state is UsageState.RECORDED
    assert list(session.usage.by_stage) == [UsageStage.REVIEW_ROLE]
    roles_run = _persisted_result().review.agents_run
    assert session.usage.by_stage[UsageStage.REVIEW_ROLE].turns == roles_run
    assert len(runner.calls) == roles_run + 1


def test_review_stage_without_usage_stdout_carries_the_friction_token(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    worktree = _worktree_with_change(make_worktree_with_change, "wt-driver-nousage")
    seed_codex_stage_run(worktree=worktree)
    runner = FakeCodexRunner(returncode=0, output_file_content=_reviewer_doc())

    with patch("cw.codex_background._post_daemon_verdict_comment"):
        _run_stage(runner)

    session = load_state().sessions[0]
    assert session.usage is not None
    assert session.usage.state is UsageState.UNAVAILABLE
    assert any(
        f.startswith("usage_unavailable: ")
        for f in _persisted_result().friction_highlights
    )


def test_run_codex_review_stage_must_fix_runs_fix_loop_to_cap_and_parks(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """A persistent MUST_FIX finding on a fix-loop lane → loop caps → blocked.

    FakeCodexRunner never edits the worktree, so the survivor is counted in
    both must_fix_initial and deferred, and the posted comment says 0 of 1
    were resolved (#1392, #1705).
    """
    worktree = _worktree_with_change(make_worktree_with_change, "wt-driver-mf")
    client = _fix_loop_client(worktree)
    _seed_client(tmp_config_dir=tmp_config_dir, worktree=worktree, client=client)
    doc = _reviewer_doc(
        [_finding(severity="MUST_FIX", file="new.py", line=1, evidence="def broken():")]
    )
    runner = FakeCodexRunner(returncode=0, output_file_content=doc)

    with (
        patch("cw.codex_driver.get_client", return_value=client),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run_stage(runner)

    result = _persisted_result()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_MUST_FIX_FINDINGS
    assert result.review.must_fix_initial == 1
    assert result.review.deferred == 1
    assert result.review.fix_cycles_used == 5
    assert result.health.fix_loop_escalated is True
    post_mock.assert_called_once()
    body = post_mock.call_args.args[1]
    assert "BLOCKING" in body
    assert "0 of 1" in body


def test_run_codex_review_stage_lane_false_over_global_true_never_builds_fix_argv(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """#2541: lane ``false`` beats global ``true`` -> zero workspace-write fix passes.

    A blocking cycle-0 verdict parks on CODEX_MUST_FIX_FINDINGS without ever
    building a fix argv, invoking a workspace-write codex, or moving HEAD.
    """
    worktree = _worktree_with_change(make_worktree_with_change, "wt-driver-optout")
    client = _fix_loop_client(worktree, lane_flag=False)
    _seed_client(tmp_config_dir=tmp_config_dir, worktree=worktree, client=client)
    _write_global_toggle(tmp_config_dir, "default_codex_fix_loop_enabled", "true")
    doc = _reviewer_doc(
        [_finding(severity="MUST_FIX", file="new.py", line=1, evidence="def broken():")]
    )
    runner = FakeCodexRunner(returncode=0, output_file_content=doc)
    head_before = git_in(worktree, "rev-parse", "HEAD")

    with (
        patch("cw.codex_driver.get_client", return_value=client),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
        patch(
            "cw.codex_fix_loop.commit._build_fix_codex_argv",
            wraps=_build_fix_codex_argv,
        ) as argv_mock,
    ):
        _run_stage(runner)

    argv_mock.assert_not_called()
    assert _workspace_write_calls(runner) == []
    result = _persisted_result()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_MUST_FIX_FINDINGS
    assert result.review.fix_cycles_used == 0
    assert result.health.fix_loop_escalated is not True
    assert git_in(worktree, "rev-parse", "HEAD") == head_before
    post_mock.assert_called_once()
    assert "BLOCKING" in post_mock.call_args.args[1]


@pytest.mark.parametrize(
    ("lane_flag", "global_flag", "expect_fix"),
    [
        (False, "true", False),
        (None, "true", True),
        (True, "false", True),
    ],
    ids=["lane-false-global-true", "lane-unset-global-true", "lane-true-global-false"],
)
def test_run_codex_review_stage_fix_loop_resolution_matrix(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
    lane_flag: bool | None,
    global_flag: str,
    expect_fix: bool,
) -> None:
    """#2541: positive controls proving the argv spy is aimed at the real call."""
    worktree = _worktree_with_change(
        make_worktree_with_change, f"wt-driver-matrix-{lane_flag}-{global_flag}"
    )
    client = _fix_loop_client(worktree, lane_flag=lane_flag)
    _seed_client(tmp_config_dir=tmp_config_dir, worktree=worktree, client=client)
    _write_global_toggle(tmp_config_dir, "default_codex_fix_loop_enabled", global_flag)
    doc = _reviewer_doc(
        [_finding(severity="MUST_FIX", file="new.py", line=1, evidence="def broken():")]
    )
    runner = FakeCodexRunner(returncode=0, output_file_content=doc)

    with (
        patch("cw.codex_driver.get_client", return_value=client),
        patch("cw.codex_background._post_daemon_verdict_comment"),
        patch(
            "cw.codex_fix_loop.commit._build_fix_codex_argv",
            wraps=_build_fix_codex_argv,
        ) as argv_mock,
    ):
        _run_stage(runner)

    result = _persisted_result()
    if expect_fix:
        assert argv_mock.call_count >= 1
        assert len(_workspace_write_calls(runner)) >= 1
        assert result.review.fix_cycles_used == 5
    else:
        argv_mock.assert_not_called()
        assert _workspace_write_calls(runner) == []
        assert result.review.fix_cycles_used == 0


def test_run_codex_review_stage_clean_with_fix_loop_enabled_states_available(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """#1705: lane fix-loop enablement threads through to the posted comment."""
    worktree = _worktree_with_change(
        make_worktree_with_change, "wt-driver-clean-loop-enabled"
    )
    client = _fix_loop_client(worktree)
    _seed_client(tmp_config_dir=tmp_config_dir, worktree=worktree, client=client)
    runner = FakeCodexRunner(returncode=0, output_file_content=_reviewer_doc())

    with (
        patch("cw.codex_driver.get_client", return_value=client),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run_stage(runner)

    assert _persisted_result().status == "stage_complete"
    post_mock.assert_called_once()
    assert "available" in post_mock.call_args.args[1].lower()


def test_run_codex_review_stage_all_roles_unparseable_parks_with_artifact(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """Unparseable output from every role → blocked; per-role summary posted (#2280)."""
    worktree = _worktree_with_change(make_worktree_with_change, "wt-driver-fail")
    seed_codex_stage_run(worktree=worktree)
    runner = FakeCodexRunner(returncode=0, output_file_content="not json{{")

    with patch("cw.codex_background._post_daemon_verdict_comment") as post_mock:
        _run_stage(runner)

    result = _persisted_result()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == CODEX_REVIEW_UNPARSEABLE
    post_mock.assert_called_once()
    assert post_mock.call_args.args[1] == result.blocker.details
    artifact = post_mock.call_args.kwargs["artifact_path"]
    assert artifact == worktree / ".claude" / "review-verdict-unparseable.md"
    assert artifact.exists()


def test_run_codex_review_stage_should_fix_only_stays_complete(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """A SHOULD_FIX-only finding (no MUST_FIX) → stays stage_complete."""
    worktree = _worktree_with_change(
        make_worktree_with_change, "wt-driver-should-fix-only"
    )
    seed_codex_stage_run(worktree=worktree)
    doc = _reviewer_doc(
        [
            _finding(
                severity="SHOULD_FIX", file="new.py", line=1, evidence="def broken():"
            )
        ]
    )
    runner = FakeCodexRunner(returncode=0, output_file_content=doc)

    with patch("cw.codex_background._post_daemon_verdict_comment"):
        _run_stage(runner)

    result = _persisted_result()
    assert result.status == "stage_complete"
    assert result.review.must_fix_initial == 0
    assert result.review.should_fix == 1
    assert result.review.deferred == 0
    assert result.review.agents_run == len(runner.calls) - 1


def test_run_codex_review_stage_threads_reasoning_effort_from_resolved_executor_config(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """The REVIEW stage config's model/reasoning_effort reach the review.

    A detached subprocess has no closure over the executor's config, so the
    driver re-resolves it from the client; this pins that the resolved
    values — not defaults — are what ``_run_codex_review_and_complete`` gets,
    and that the session id threaded through is the driver's own.
    """
    worktree = make_git_repo("wt-driver-effort")
    client = ClientConfig(
        name="test",
        workspace_path=worktree,
        default_branch="main",
        pipeline=StagePipelineConfig(
            executors={
                Stage.REVIEW: StageExecutorConfig(
                    backend=CODEX_BACKEND,
                    model="gpt-test",
                    reasoning_effort=ReasoningEffort.MAX,
                )
            }
        ),
    )
    _seed_client(tmp_config_dir=tmp_config_dir, worktree=worktree, client=client)
    captured: dict[str, object] = {}

    def _spy_run_review(**kwargs: object) -> tuple[AutoDevResult, None]:
        captured.update(kwargs)
        blocked = make_blocked(
            ticket_id="T-1",
            worktree=worktree,
            reason=CODEX_REVIEW_UNPARSEABLE,
            stage_reached="stage3_review",
        )
        return blocked, None

    with (
        patch("cw.codex_driver.get_client", return_value=client),
        patch("cw.codex_background.run_review_with_fix_loop", _spy_run_review),
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run_stage(FakeCodexRunner(returncode=0))

    assert captured["session_id"] == "sess-1"
    assert captured["reasoning_effort"] == "max"
    assert captured["model"] == "gpt-test"


def test_run_codex_review_stage_threads_sandbox_modes_from_resolved_executor_config(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """The REVIEW stage config's sandbox modes reach the review (#1767).

    End-to-end wiring: driver -> ``_run_codex_review_and_complete`` ->
    ``_review_and_confirm`` -> ``run_review_with_fix_loop``. Every hop is a
    defaulted kwarg, so a dropped one would silently fall back to the default;
    the reviewer value here is the non-default, so it cannot.
    """
    worktree = make_git_repo("wt-driver-sandbox")
    client = ClientConfig(
        name="test",
        workspace_path=worktree,
        default_branch="main",
        pipeline=StagePipelineConfig(
            executors={
                Stage.REVIEW: StageExecutorConfig(
                    backend=CODEX_BACKEND,
                    reviewer_sandbox_mode=SandboxMode.READ_ONLY,
                    fix_sandbox_mode=SandboxMode.WORKSPACE_WRITE,
                )
            }
        ),
    )
    _seed_client(tmp_config_dir=tmp_config_dir, worktree=worktree, client=client)
    captured: dict[str, object] = {}

    def _spy_run_review(**kwargs: object) -> tuple[AutoDevResult, None]:
        captured.update(kwargs)
        blocked = make_blocked(
            ticket_id="T-1",
            worktree=worktree,
            reason=CODEX_REVIEW_UNPARSEABLE,
            stage_reached="stage3_review",
        )
        return blocked, None

    with (
        patch("cw.codex_driver.get_client", return_value=client),
        patch("cw.codex_background.run_review_with_fix_loop", _spy_run_review),
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run_stage(FakeCodexRunner(returncode=0))

    assert captured["reviewer_sandbox_mode"] == "read-only"
    assert captured["fix_sandbox_mode"] == "workspace-write"


def test_run_codex_review_stage_no_running_task_raises(
    tmp_config_dir: Path,
    make_worktree_with_change: Callable[..., Path],
) -> None:
    """A session with no matching RUNNING dev-queue row is refused."""
    worktree = _worktree_with_change(make_worktree_with_change, "wt-driver-no-task")
    write_clients_yaml(ClientSpec("test", str(worktree)))
    save_state(
        CwState(
            sessions=[
                _make_daemon_session(id="sess-2", client="test", worktree_path=worktree)
            ]
        )
    )

    with pytest.raises(CwError, match="T-missing"):
        run_codex_review_stage(
            ticket_id="T-missing",
            session_id="sess-2",
            wall_clock_budget_seconds=None,
        )


def test_run_codex_review_stage_unknown_session_raises(
    tmp_config_dir: Path,
) -> None:
    """No session at all in state → CwError."""
    with pytest.raises(CwError, match="sess-unknown"):
        run_codex_review_stage(
            ticket_id="T-1",
            session_id="sess-unknown",
            wall_clock_budget_seconds=None,
        )


def test_run_codex_review_stage_no_worktree_path_raises(
    tmp_config_dir: Path,
) -> None:
    """A session with no worktree_path cannot be reviewed → CwError."""
    write_clients_yaml(ClientSpec("test", "/tmp/does-not-matter"))
    save_state(
        CwState(
            sessions=[
                _make_daemon_session(id="sess-3", client="test", worktree_path=None)
            ]
        )
    )
    from cw.dev_queue import save_dev_queue

    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="T-1",
                    client="test",
                    stage=Stage.REVIEW,
                    status=QueueItemStatus.RUNNING,
                    session_id="sess-3",
                )
            ]
        )
    )

    with pytest.raises(CwError, match="worktree"):
        run_codex_review_stage(
            ticket_id="T-1",
            session_id="sess-3",
            wall_clock_budget_seconds=None,
        )


def test_codex_driver_module_not_imported_by_executor() -> None:
    """D-1 process-boundary invariant: cw.executor never imports cw.codex_driver.

    codex_driver.py owns the ``cw codex run`` subprocess entry point and is
    invoked only as a subprocess of CodexExecutor.spawn() (RFC 0014 S1) — a
    module-level (or any) import the other way would collapse that boundary.
    """
    repo_root = Path(__file__).resolve().parent.parent
    executor_files = list((repo_root / "src" / "cw" / "executor").rglob("*.py"))
    assert executor_files, "expected to find files under src/cw/executor"
    for path in executor_files:
        text = path.read_text(encoding="utf-8")
        assert "codex_driver" not in text, f"{path} references codex_driver"


def test_stage_constants_are_stage_agnostic_strings() -> None:
    assert STAGE_REVIEW == "review"
    assert STAGE_PLAN == "plan"
    assert STAGE_IMPL == "impl"
    assert STAGE_FINALIZE == "finalize"


def test_run_codex_finalize_stage_loads_finalize_row_no_sandbox_no_budget(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """#3062: the FINALIZE driver reads only model and reasoning effort."""
    worktree = tmp_path / "wt-finalize"
    worktree.mkdir()
    seed_codex_stage_run(worktree=worktree, stage=Stage.FINALIZE)
    runner = FakeCodexRunner()
    with patch("cw.codex_driver.run_finalize_stage_and_complete") as run_finalize:
        run_codex_finalize_stage(
            ticket_id="T-1",
            session_id="sess-1",
            wall_clock_budget_seconds=900,
            runner=runner,
        )
    kwargs = run_finalize.call_args.kwargs
    assert isinstance(kwargs["runner"], RecordingRunner)
    assert kwargs["runner"].inner is runner
    assert kwargs["runner"].kind is UsageStage.FINALIZE
    assert kwargs["runner"].accumulator is kwargs["usage"]
    assert kwargs["task"].stage is Stage.FINALIZE
    assert kwargs["worktree"] == worktree
    assert kwargs["sid"] == "sess-1"
    assert kwargs["client"].name == "test"
    assert "wall_clock_budget_seconds" not in kwargs
    assert "sandbox_mode" not in kwargs
    assert set(kwargs) == {
        "runner",
        "task",
        "worktree",
        "client",
        "sid",
        "sess_name",
        "model",
        "reasoning_effort",
        "usage",
        "review_monitor_opt_in",
    }


def test_run_codex_finalize_stage_defaults_to_the_real_runner(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    worktree = tmp_path / "wt-finalize-real"
    worktree.mkdir()
    seed_codex_stage_run(worktree=worktree, stage=Stage.FINALIZE)
    with (
        patch("cw.codex_driver.run_finalize_stage_and_complete") as run_finalize,
        patch("cw.codex_driver.RealCodexRunner") as real_runner,
    ):
        run_codex_finalize_stage(
            ticket_id="T-1", session_id="sess-1", wall_clock_budget_seconds=None
        )
    assert run_finalize.call_args.kwargs["runner"].inner is real_runner.return_value


def test_run_codex_plan_stage_loads_the_plan_row_and_ignores_the_budget(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """#3060: the PLAN driver re-derives its run from the PLAN row and session."""
    worktree = tmp_path / "wt-plan"
    worktree.mkdir()
    seed_codex_stage_run(worktree=worktree, stage=Stage.PLAN)
    runner = FakeCodexRunner()
    with patch("cw.codex_driver.run_plan_stage_and_complete") as run_plan:
        run_codex_plan_stage(
            ticket_id="T-1",
            session_id="sess-1",
            wall_clock_budget_seconds=900,
            runner=runner,
        )
    kwargs = run_plan.call_args.kwargs
    assert isinstance(kwargs["runner"], RecordingRunner)
    assert kwargs["runner"].inner is runner
    assert kwargs["runner"].kind is UsageStage.PLAN
    assert kwargs["runner"].accumulator is kwargs["usage"]
    assert kwargs["task"].stage is Stage.PLAN
    assert kwargs["worktree"] == worktree
    assert kwargs["sid"] == "sess-1"
    assert kwargs["client"].name == "test"
    assert "wall_clock_budget_seconds" not in kwargs
    assert set(kwargs) == {
        "runner",
        "task",
        "worktree",
        "client",
        "sid",
        "sess_name",
        "model",
        "reasoning_effort",
        "usage",
    }


def test_run_codex_impl_stage_loads_impl_row_with_fix_sandbox_no_budget(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """#3061: the IMPL driver re-derives its run from the IMPL row and session."""
    worktree = tmp_path / "wt-impl"
    worktree.mkdir()
    seed_codex_stage_run(worktree=worktree, stage=Stage.IMPL)
    runner = FakeCodexRunner()
    with patch("cw.codex_driver.run_impl_stage_and_complete") as run_impl:
        run_codex_impl_stage(
            ticket_id="T-1",
            session_id="sess-1",
            wall_clock_budget_seconds=900,
            runner=runner,
        )
    kwargs = run_impl.call_args.kwargs
    assert isinstance(kwargs["runner"], RecordingRunner)
    assert kwargs["runner"].inner is runner
    assert kwargs["runner"].kind is UsageStage.IMPL
    assert kwargs["runner"].accumulator is kwargs["usage"]
    assert kwargs["task"].stage is Stage.IMPL
    assert kwargs["worktree"] == worktree
    assert kwargs["sid"] == "sess-1"
    assert kwargs["client"].name == "test"
    assert kwargs["sandbox_mode"] is StageExecutorConfig().fix_sandbox_mode
    assert "wall_clock_budget_seconds" not in kwargs
    assert set(kwargs) == {
        "runner",
        "task",
        "worktree",
        "client",
        "sid",
        "sess_name",
        "model",
        "reasoning_effort",
        "sandbox_mode",
        "usage",
    }


_PRICE = ModelPrice(
    input_usd_per_mtok=1.0, cached_input_usd_per_mtok=0.5, output_usd_per_mtok=2.0
)


@pytest.mark.parametrize(
    ("stage", "driver_name", "runner_attr", "kind"),
    [
        (
            Stage.PLAN,
            "run_codex_plan_stage",
            "run_plan_stage_and_complete",
            UsageStage.PLAN,
        ),
        (
            Stage.IMPL,
            "run_codex_impl_stage",
            "run_impl_stage_and_complete",
            UsageStage.IMPL,
        ),
        (
            Stage.FINALIZE,
            "run_codex_finalize_stage",
            "run_finalize_stage_and_complete",
            UsageStage.FINALIZE,
        ),
        (
            Stage.REVIEW,
            "run_codex_review_stage",
            "_run_codex_review_and_complete",
            UsageStage.REVIEW_ROLE,
        ),
    ],
)
def test_each_stage_builds_its_accumulator_from_the_model_price_map(
    tmp_config_dir: Path,
    tmp_path: Path,
    stage: Stage,
    driver_name: str,
    runner_attr: str,
    kind: UsageStage,
) -> None:
    """#3063: the driver is the one place the accumulator is created."""
    worktree = tmp_path / "wt-prices"
    worktree.mkdir()
    seed_codex_stage_run(worktree=worktree, stage=stage)
    config = StageExecutorConfig(
        backend="codex", model="gpt-x", model_prices={"gpt-x": _PRICE}
    )
    with (
        patch(f"cw.codex_driver.{runner_attr}") as stage_run,
        patch("cw.codex_driver.resolve_executor_config", return_value=config),
    ):
        getattr(driver, driver_name)(
            ticket_id="T-1",
            session_id="sess-1",
            wall_clock_budget_seconds=None,
            runner=FakeCodexRunner(
                stdout=codex_usage_stdout(input_tokens=1000, output_tokens=100)
            ),
        )

    kwargs = stage_run.call_args.kwargs
    runner = kwargs["runner"]
    assert runner.kind is kind
    runner.run(worktree, ["codex", "exec", "--json", "-m", "gpt-x"], None)
    snapshot = kwargs["usage"].snapshot()
    assert snapshot is not None
    assert snapshot.cost_breakdown == pytest.approx({"gpt-x": 0.0012})
