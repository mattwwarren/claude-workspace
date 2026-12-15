"""Tests for cw.codex_review._roles — per-role codex execution, failure
classification, and diagnostics persistence (#1236, #1239, #1330, #1364)."""

from __future__ import annotations

import json
import logging
import uuid
from pathlib import Path

import pytest

from cw.codex_review import (
    _MIN_ROLE_TIMEOUT_SECONDS,
    CODEX_BUDGET_EXHAUSTED,
    CODEX_ERROR,
    CODEX_INPUT_TOO_LARGE,
    CODEX_MODEL_CAPACITY,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_TIMEOUT,
    CODEX_USAGE_LIMIT,
    _build_generic_codex_argv,
    _classify_codex_failure,
    _codex_scratch_dir,
    _is_audit_flag_rejection,
    _is_model_capacity_error,
    _reasoning_effort_argv,
    _run_codex_role,
    run_codex_roles,
)
from cw.codex_review._audit_events import _extract_terminal_error_message
from cw.codex_review._const import _exec_policy_argv
from cw.codex_review._roles import (
    _classify_codex_output,
    _input_too_large,
    _parse_codex_output,
    _role_budget,
    _role_deadline,
    _RoleBudget,
    _run_codex_with_audit_degrade,
)
from cw.codex_runner import CodexRunResult
from cw.config import state_dir
from cw.executor_diagnostics import ExecutorFailure, diagnostics_bundle_dir
from cw.models import CODEX_BACKEND
from cw.read_only_guard import (
    READ_ONLY_ROLE_WROTE,
    SNAPSHOT_FAILED,
    ReadOnlyTurnRefusedError,
)
from cw.review_findings import (
    RejectedFinding,
    ReviewerFindingsDocument,
    ReviewerRunFailure,
    ReviewerRunMetrics,
)
from tests._backend_mcp_helpers import stage_mcp_config
from tests._codex_review_helpers import (
    TEST_OWNER,
    _Clock,
    _finding_payload,
    _ok_result,
    _SequencedRunner,
    guard_repo,
)
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.review_builders import _without_evidence
from tests.test_codex_review_const import _LEAN_LITERAL

_AUDIT_FIXTURE_DIR = Path(__file__).parent / "fixtures" / "codex_audit_events"


def _audit_fixture(name: str) -> str:
    return (_AUDIT_FIXTURE_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# _codex_scratch_dir
# ---------------------------------------------------------------------------


class TestCodexScratchDir:
    def test_under_state_dir_not_tmp(self) -> None:
        scratch = _codex_scratch_dir("sess-abc")
        # Must resolve under state_dir() (~/.local/share/cw in production, a
        # snap-readable home path) — never tempfile.TemporaryDirectory()'s /tmp.
        assert scratch.is_relative_to(state_dir())
        assert scratch == state_dir() / "codex-review" / "sess-abc"
        assert scratch.is_dir()


# ---------------------------------------------------------------------------
# _build_generic_codex_argv
# ---------------------------------------------------------------------------


class TestBuildGenericCodexArgv:
    def test_with_model(self, tmp_path: Path) -> None:
        argv = _build_generic_codex_argv(
            model="gpt-5",
            reasoning_effort=None,
            schema_path=tmp_path / "s.json",
            output_path=tmp_path / "o.json",
        )
        assert argv[:2] == ["codex", "exec"]
        assert "review" not in argv
        assert "--base" not in argv
        assert argv[-2:] == ["-m", "gpt-5"]

    def test_no_model(self, tmp_path: Path) -> None:
        argv = _build_generic_codex_argv(
            model=None,
            reasoning_effort=None,
            schema_path=tmp_path / "s.json",
            output_path=tmp_path / "o.json",
        )
        assert "-m" not in argv

    def test_reasoning_effort_pinned_before_trailing_model(
        self, tmp_path: Path
    ) -> None:
        argv = _build_generic_codex_argv(
            model="gpt-5",
            reasoning_effort="max",
            schema_path=tmp_path / "s.json",
            output_path=tmp_path / "o.json",
        )
        idx = argv.index("model_reasoning_effort=max")
        assert argv[idx - 1] == "-c"
        assert idx < argv.index("--output-schema")
        assert argv[-2:] == ["-m", "gpt-5"]

    def test_unpinned_reasoning_effort_emits_no_override(self, tmp_path: Path) -> None:
        # None emits no effort pair at all: the effort the developer's
        # config.toml sets (or codex's built-in default) applies (#4253).
        # The approval override (#1767) is not an effort pin and always rides.
        argv = _build_generic_codex_argv(
            model=None,
            reasoning_effort=None,
            schema_path=tmp_path / "s.json",
            output_path=tmp_path / "o.json",
        )
        assert not any(a.startswith("model_reasoning_effort=") for a in argv)
        assert argv[2:4] == ["-c", "approval_policy=never"]

    def test_explicit_none_level_still_emits_override(self) -> None:
        # "none" is a real codex level, distinct from the unpinned None.
        assert _reasoning_effort_argv("none") == [
            "-c",
            "model_reasoning_effort=none",
        ]

    def test_no_sandbox_flag_is_set(self, tmp_path: Path) -> None:
        # #4253: cw passes no --sandbox; the developer's codex configuration
        # decides, model or no model.
        argv = _build_generic_codex_argv(
            model=None,
            reasoning_effort=None,
            schema_path=tmp_path / "s.json",
            output_path=tmp_path / "o.json",
        )
        assert "--sandbox" not in argv
        assert "--ignore-user-config" not in argv

    @pytest.mark.parametrize("model", [None, "gpt-5"])
    def test_json_and_ephemeral_always_set(
        self, tmp_path: Path, model: str | None
    ) -> None:
        # #1710: the JSONL audit stream and the no-session-file posture are
        # unconditional, model or no model.
        argv = _build_generic_codex_argv(
            model=model,
            reasoning_effort=None,
            schema_path=tmp_path / "s.json",
            output_path=tmp_path / "o.json",
        )
        assert "--json" in argv
        assert "--ephemeral" in argv
        # The trailing "-m <model>" append contract is unchanged.
        if model is not None:
            assert argv[-2:] == ["-m", model]


class TestLeanProfileInReviewerArgv:
    """The lean block (#1711) sits right after the policy pair, before ``--json``."""

    def test_lean_block_follows_the_policy_pair(self, tmp_path: Path) -> None:
        argv = _build_generic_codex_argv(
            model="gpt-5",
            reasoning_effort="high",
            schema_path=tmp_path / "s.json",
            output_path=tmp_path / "o.json",
        )
        assert argv[2:4] == _exec_policy_argv()
        assert argv[4 : 4 + len(_LEAN_LITERAL)] == _LEAN_LITERAL
        assert argv[4 + len(_LEAN_LITERAL)] == "--json"
        assert argv[-2:] == ["-m", "gpt-5"]
        assert "--sandbox" not in argv
        assert argv.count("approval_policy=never") == 1


def _lean_argv(tmp_path: Path, *, lean_profile: bool = True) -> list[str]:
    return _build_generic_codex_argv(
        model=None,
        reasoning_effort=None,
        schema_path=tmp_path / "s.json",
        output_path=tmp_path / "o.json",
        lean_profile=lean_profile,
    )


_BLANKET_MCP_OVERRIDE = "mcp_servers={}"


class TestExecPolicyArgv:
    def test_seam_emits_only_the_approval_override(self) -> None:
        assert _exec_policy_argv() == ["-c", "approval_policy=never"]


class TestLeanLaunchDisablesDeclaredMcp:
    """Lean launches disable each user/system-layer MCP server by name (#4253).

    ``-c mcp_servers={}`` alone leaves a configured server enabled
    (codex-cli 0.177.1), and a later blanket override would wipe an earlier
    by-name one, so the disables follow it.
    """

    def test_two_declared_servers_are_each_disabled_after_the_blanket(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        codex_home = tmp_path / "codex-two-servers"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            '[mcp_servers.linear]\ncommand = "x"\n\n'
            '[mcp_servers.second]\ncommand = "y"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("CODEX_HOME", str(codex_home))

        argv = _lean_argv(tmp_path)

        lean_end = 4 + len(_LEAN_LITERAL)
        assert argv[4:lean_end] == _LEAN_LITERAL
        blanket = argv.index(_BLANKET_MCP_OVERRIDE)
        json_at = argv.index("--json")
        for name in ("linear", "second"):
            token = f"mcp_servers.{name}.enabled=false"
            assert argv.count(token) == 1
            at = argv.index(token)
            assert argv[at - 1] == "-c"
            assert blanket < at < json_at
        assert argv[lean_end:json_at] == [
            "-c",
            "mcp_servers.linear.enabled=false",
            "-c",
            "mcp_servers.second.enabled=false",
        ]

    def test_station_argv_has_no_mcp_override(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stage_mcp_config(monkeypatch, tmp_path, CODEX_BACKEND, "enabled")
        argv = _lean_argv(tmp_path, lean_profile=False)
        assert not any(token.startswith("mcp_servers") for token in argv)

    def test_malformed_layer_contributes_no_names(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stage_mcp_config(monkeypatch, tmp_path, CODEX_BACKEND, "malformed")
        argv = _lean_argv(tmp_path)
        assert not any(token.endswith(".enabled=false") for token in argv)
        assert argv[4 : 4 + len(_LEAN_LITERAL)] == _LEAN_LITERAL

    def test_undisableable_name_fails_the_role_without_launching(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # The inner quotes make a server literally named ``bad.name``.
        stage_mcp_config(
            monkeypatch, tmp_path, CODEX_BACKEND, "enabled", server='"bad.name"'
        )
        runner = _SequencedRunner([])
        with caplog.at_level(logging.WARNING, logger="cw.codex_review._roles"):
            docs, failures, _metrics, _rejected = run_codex_roles(
                runner=runner,
                worktree=guard_repo(tmp_path),
                owner=TEST_OWNER,
                roles=["Code Quality Reviewer"],
                prompts_by_role={"Code Quality Reviewer": "p"},
                model=None,
                reasoning_effort=None,
                wall_clock_budget_seconds=None,
                session_id="s-bad-mcp",
            )
        assert docs == []
        (failure,) = failures
        assert failure.role == "Code Quality Reviewer"
        assert failure.reason == CODEX_ERROR
        assert failure.detail is not None
        assert "bad.name" in failure.detail
        assert runner.calls == []
        messages = [r.getMessage() for r in caplog.records]
        assert any(
            "Code Quality Reviewer" in m and "bad.name" in m and "not launched" in m
            for m in messages
        ), messages


# ---------------------------------------------------------------------------
# run_codex_roles — shared deadline (Comment 3)
# ---------------------------------------------------------------------------


class TestRunCodexRoles:
    def test_all_complete_within_budget(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [_ok_result(findings=[_finding_payload()]), _ok_result()]
        )
        docs, failures, metrics_by_role, _pre_rejected = run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer", "SysAdmin Reviewer"],
            prompts_by_role={
                "Code Quality Reviewer": "p1",
                "SysAdmin Reviewer": "p2",
            },
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=3600,
            session_id="s-review",
        )
        assert len(docs) == 2
        assert failures == []
        assert len(docs[0].findings) == 1
        assert docs[0].findings[0].severity == "MUST_FIX"
        assert set(metrics_by_role) == {"Code Quality Reviewer", "SysAdmin Reviewer"}

    def test_none_budget_gives_none_timeout(self, tmp_path: Path) -> None:
        runner = _SequencedRunner([_ok_result(), _ok_result()])
        run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer", "SysAdmin Reviewer"],
            prompts_by_role={
                "Code Quality Reviewer": "p1",
                "SysAdmin Reviewer": "p2",
            },
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-review",
        )
        assert all(call["timeout"] is None for call in runner.calls)

    def test_floor_respected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Test Reviewer SHOULD_FIX 9 (#1236): a real clock + 3600s budget
        # never approaches the floor, so the old version of this test never
        # actually exercised `max(int(remaining), _MIN_ROLE_TIMEOUT_SECONDS)`.
        # Deterministic clock: deadline=100 (call0); role1's remaining =
        # 100 - 69 = 31 seconds — just above the 30s skip threshold, close
        # enough to the floor that the clamp is genuinely in play.
        monkeypatch.setattr("cw.codex_review._roles.time.monotonic", _Clock([0, 69]))
        runner = _SequencedRunner([_ok_result()])
        run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer"],
            prompts_by_role={"Code Quality Reviewer": "p1"},
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=100,
            session_id="s-review",
        )
        assert runner.calls[0]["timeout"] == 31

    def test_budget_exhausted_skips_later_role(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # deadline=100 (call0). Each successful _run_codex_role now consumes two
        # extra monotonic() reads (start/end duration capture, #1239), so the
        # deadline-remaining reads land at call1 (role1: 100>30 run), call4
        # (role2: 100>30 run), call7 (role3: remaining=100-80=20<=30 -> skip).
        monkeypatch.setattr(
            "cw.codex_review._roles.time.monotonic", _Clock([0, 0, 0, 0, 0, 0, 0, 80])
        )
        runner = _SequencedRunner([_ok_result(), _ok_result()])
        with caplog.at_level(logging.WARNING):
            docs, failures, metrics_by_role, _pre_rejected = run_codex_roles(
                runner=runner,
                worktree=guard_repo(tmp_path),
                owner=TEST_OWNER,
                roles=[
                    "Code Quality Reviewer",
                    "SysAdmin Reviewer",
                    "Data Safety Reviewer",
                ],
                prompts_by_role={
                    "Code Quality Reviewer": "p1",
                    "SysAdmin Reviewer": "p2",
                    "Data Safety Reviewer": "p3",
                },
                model=None,
                reasoning_effort=None,
                wall_clock_budget_seconds=100,
                session_id="s-review",
            )
        assert len(docs) == 2
        assert len(failures) == 1
        assert failures[0].role == "Data Safety Reviewer"
        assert failures[0].reason == CODEX_BUDGET_EXHAUSTED
        assert len(runner.calls) == 2  # third role never ran
        # #1710: a budget-exhausted skip never invokes codex, so it contributes
        # no metrics entry; every role that did invoke it gets one.
        assert set(metrics_by_role) == {"Code Quality Reviewer", "SysAdmin Reviewer"}

    def test_per_role_failure_logged(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = _SequencedRunner(
            [CodexRunResult(returncode=1, stdout="", stderr="boom")]
        )
        with caplog.at_level(logging.WARNING):
            docs, failures, metrics_by_role, _pre_rejected = run_codex_roles(
                runner=runner,
                worktree=guard_repo(tmp_path),
                owner=TEST_OWNER,
                roles=["Code Quality Reviewer"],
                prompts_by_role={"Code Quality Reviewer": "p"},
                model=None,
                reasoning_effort=None,
                wall_clock_budget_seconds=None,
                session_id="s-review",
            )
        assert docs == []
        assert failures[0].reason == CODEX_ERROR
        assert any(
            "Code Quality Reviewer" in r.getMessage()
            for r in caplog.records
            if r.levelno == logging.WARNING
        )
        # #1710: metrics parsing must not crash on a failed role's empty stdout.
        assert set(metrics_by_role) == {"Code Quality Reviewer"}
        assert metrics_by_role["Code Quality Reviewer"]["terminal_event"] is None

    def test_timeout_and_unparseable_failures(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [
                CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True),
                CodexRunResult(
                    returncode=0, stdout="", stderr="", output_file_content="not json"
                ),
            ]
        )
        _docs, failures, metrics_by_role, _pre_rejected = run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer", "SysAdmin Reviewer"],
            prompts_by_role={
                "Code Quality Reviewer": "p1",
                "SysAdmin Reviewer": "p2",
            },
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-review",
        )
        reasons = {f.role: f.reason for f in failures}
        assert reasons["Code Quality Reviewer"] == CODEX_TIMEOUT
        assert reasons["SysAdmin Reviewer"] == CODEX_REVIEW_UNPARSEABLE
        # #1710: both failure branches still yield a (best-effort, all-default)
        # metrics entry rather than crashing or omitting the role.
        assert set(metrics_by_role) == {"Code Quality Reviewer", "SysAdmin Reviewer"}
        assert all(m["thread_id"] is None for m in metrics_by_role.values())

    def test_native_review_schema_mismatch_one_role_others_succeed(
        self, tmp_path: Path
    ) -> None:
        # MUST_FIX 5 (#1236): synthetic fixture reproducing the historical
        # native-review schema/prose mismatch. Pre-#1236, ``codex exec
        # review`` was fed a schema it sometimes ignored, replying with the
        # OLD ``{must_fix_initial, should_fix, deferred}``-shaped payload (or
        # raw prose) instead of the per-role ReviewerFindingsDocument shape.
        # That payload fails schema validation for the role that produced it
        # (correctly classified as unparseable) but must NOT take down the
        # whole run — the other, well-behaved roles' documents still survive.
        old_shape_payload = json.dumps(
            {"must_fix_initial": 1, "should_fix": 2, "deferred": 0}
        )
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=0,
                    stdout="",
                    stderr="",
                    output_file_content=old_shape_payload,
                ),
                _ok_result(role="SysAdmin Reviewer"),
            ]
        )
        docs, failures, metrics_by_role, _pre_rejected = run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer", "SysAdmin Reviewer"],
            prompts_by_role={
                "Code Quality Reviewer": "p1",
                "SysAdmin Reviewer": "p2",
            },
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-review",
        )
        assert len(docs) == 1
        assert docs[0].reviewer_role == "SysAdmin Reviewer"
        assert len(failures) == 1
        assert failures[0].role == "Code Quality Reviewer"
        assert failures[0].reason == CODEX_REVIEW_UNPARSEABLE
        assert set(metrics_by_role) == {"Code Quality Reviewer", "SysAdmin Reviewer"}

    def test_stdin_carries_prompt(self, tmp_path: Path) -> None:
        runner = _SequencedRunner([_ok_result()])
        run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer"],
            prompts_by_role={"Code Quality Reviewer": "PROMPT BODY"},
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-review",
        )
        assert runner.calls[0]["stdin"] == "PROMPT BODY"

    def test_scratch_dir_cleaned_up_on_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # MUST_FIX 1 (#1236): the scratch dir under state_dir() must not leak
        # after a normal, fully-successful run.
        fixed_uuid = uuid.UUID("11111111-1111-1111-1111-111111111111")
        monkeypatch.setattr("cw.codex_review._roles.uuid.uuid4", lambda: fixed_uuid)
        runner = _SequencedRunner([_ok_result()])
        run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer"],
            prompts_by_role={"Code Quality Reviewer": "p"},
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-review",
        )
        assert not (state_dir() / "codex-review" / fixed_uuid.hex).exists()

    def test_scratch_dir_cleaned_up_on_role_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Cleanup must happen on the failure path too, not only on success.
        fixed_uuid = uuid.UUID("22222222-2222-2222-2222-222222222222")
        monkeypatch.setattr("cw.codex_review._roles.uuid.uuid4", lambda: fixed_uuid)
        runner = _SequencedRunner(
            [CodexRunResult(returncode=1, stdout="", stderr="boom")]
        )
        run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer"],
            prompts_by_role={"Code Quality Reviewer": "p"},
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-review",
        )
        assert not (state_dir() / "codex-review" / fixed_uuid.hex).exists()


# ---------------------------------------------------------------------------
# _classify_codex_failure — typed failure taxonomy (#1239)
# ---------------------------------------------------------------------------


class TestClassifyCodexFailure:
    def test_timeout(self) -> None:
        result = CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True)
        assert _classify_codex_failure(result) == "timeout"

    def test_spawn_error_command_not_found(self) -> None:
        result = CodexRunResult(
            returncode=127, stdout="", stderr="codex: command not found"
        )
        assert _classify_codex_failure(result) == "spawn_error"

    def test_nonzero_exit(self) -> None:
        result = CodexRunResult(returncode=1, stdout="", stderr="boom")
        assert _classify_codex_failure(result) == "nonzero_exit"

    def test_nonzero_exit_capacity_shaped_stdout_still_classifies_as_nonzero_exit(
        self,
    ) -> None:
        # #1836 pins the category taxonomy: the model-capacity reclassification
        # happens on the coarse ReviewerRunFailure.reason inside
        # _run_codex_role, never on the fine-grained ExecutorFailureCategory
        # (which is shared with codex_fix_loop and the aider executor).
        result = CodexRunResult(
            returncode=1,
            stdout=_audit_fixture("capacity_turn_failed.jsonl"),
            stderr="",
        )
        assert _classify_codex_failure(result) == "nonzero_exit"

    def test_missing_output(self) -> None:
        result = CodexRunResult(
            returncode=0, stdout="", stderr="", output_file_content=None
        )
        assert _classify_codex_failure(result) == "missing_output"

    def test_empty_output(self) -> None:
        result = CodexRunResult(
            returncode=0, stdout="", stderr="", output_file_content="   "
        )
        assert _classify_codex_failure(result) == "empty_output"

    def test_invalid_json(self) -> None:
        result = CodexRunResult(
            returncode=0, stdout="", stderr="", output_file_content="{not json"
        )
        assert _classify_codex_failure(result) == "invalid_json"

    def test_schema_mismatch(self) -> None:
        result = CodexRunResult(
            returncode=0,
            stdout="",
            stderr="",
            output_file_content='{"unexpected": "shape"}',
        )
        assert _classify_codex_failure(result) == "schema_mismatch"

    def test_schema_mismatch_degraded_status_with_blank_detail(self) -> None:
        # #1794/#1806 repro shape: a reviewer self-reports status="degraded"
        # with findings attached but no stated reason -- the #1806 validator
        # now rejects this at parse time, so it classifies as a schema
        # mismatch instead of silently surviving as a "valid" degraded doc.
        payload = json.dumps(
            {
                "reviewer_role": "R",
                "status": "degraded",
                "detail": "",
                "findings": [
                    _finding_payload(summary="Bug one", evidence="def one():"),
                    _finding_payload(summary="Bug two", evidence="def two():"),
                ],
            }
        )
        result = CodexRunResult(
            returncode=0, stdout="", stderr="", output_file_content=payload
        )
        assert _classify_codex_failure(result) == "schema_mismatch"


def _bundle_file(session_id: str, role_slug: str, category: str) -> Path:
    """Return the single bundle JSON matching *role_slug*/*category* (#1330).

    Filenames now carry an ``occurred_at`` timestamp suffix (item 7), so exact
    filenames are no longer stable across a test run — glob on the stable
    prefix instead.
    """
    bundle = diagnostics_bundle_dir(session_id)
    matches = [
        p
        for p in bundle.glob(f"{role_slug}-{category}-*.json")
        if not p.name.endswith(("-schema.json", "-output.json"))
    ]
    assert len(matches) == 1, (
        f"expected exactly one {role_slug}-{category}-*.json bundle file, "
        f"found {matches}"
    )
    return matches[0]


def _run_one_role(
    runner: _SequencedRunner,
    tmp_path: Path,
    *,
    session_id: str = "sess-diag",
    role: str = "Code Quality Reviewer",
) -> tuple[
    ReviewerFindingsDocument | None,
    ReviewerRunFailure | None,
    ReviewerRunMetrics,
    list[RejectedFinding],
]:
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    return _run_codex_role(
        runner=runner,
        worktree=guard_repo(tmp_path),
        owner=TEST_OWNER,
        role=role,
        prompt="p",
        model=None,
        reasoning_effort=None,
        timeout_seconds=None,
        scratch_dir=scratch,
        session_id=session_id,
    )


@pytest.mark.parametrize("role", ["Plan Reviewer", "Plan Soundness Reviewer"])
def test_plan_station_roles_do_not_receive_the_reviewer_profile(
    tmp_path: Path, role: str
) -> None:
    runner = _SequencedRunner([_ok_result()])
    _run_one_role(runner, tmp_path, role=role)

    argv = runner.calls[0]["argv"]
    assert isinstance(argv, list)
    assert "--strict-config" not in argv
    assert "project_doc_max_bytes=0" not in argv


def test_run_codex_role_spawn_error_surfaces_codex_error_reason(
    tmp_path: Path,
) -> None:
    """A spawn_error-shaped CodexRunResult (codex binary missing) surfaces as
    ReviewerRunFailure.reason == CODEX_ERROR through _CATEGORY_TO_REASON, while
    the persisted bundle's category stays the fine-grained 'spawn_error'."""
    runner = _SequencedRunner(
        [CodexRunResult(returncode=127, stdout="", stderr="codex: command not found")]
    )
    _doc, failure, _metrics, _rejected = _run_one_role(
        runner, tmp_path, session_id="sess-spawn"
    )
    assert failure is not None
    assert failure.reason == CODEX_ERROR
    path = _bundle_file("sess-spawn", "code-quality-reviewer", "spawn_error")
    persisted = ExecutorFailure.model_validate_json(path.read_text())
    assert persisted.category == "spawn_error"


def test_run_codex_role_model_capacity_surfaces_transient_reason(
    tmp_path: Path,
) -> None:
    """#1836: a turn.failed model-capacity error must classify as the
    transient CODEX_MODEL_CAPACITY reason, not the parking CODEX_ERROR."""
    runner = _SequencedRunner(
        [
            CodexRunResult(
                returncode=1,
                stdout=_audit_fixture("capacity_turn_failed.jsonl"),
                stderr="",
            )
        ]
    )
    _doc, failure, _metrics, _rejected = _run_one_role(
        runner, tmp_path, session_id="sess-capacity"
    )
    assert failure is not None
    assert failure.reason == CODEX_MODEL_CAPACITY
    # diagnostics bundle stays keyed by the fine-grained category
    # (nonzero_exit) — the reason override does not touch persistence.
    path = _bundle_file("sess-capacity", "code-quality-reviewer", "nonzero_exit")
    persisted = ExecutorFailure.model_validate_json(path.read_text())
    assert persisted.category == "nonzero_exit"


def test_run_codex_role_unrelated_nonzero_exit_still_codex_error(
    tmp_path: Path,
) -> None:
    """A plain nonzero exit (no capacity phrasing anywhere in stdout)
    must keep parking as CODEX_ERROR — #1836's fix must not blanket-
    retry every turn.failed."""
    runner = _SequencedRunner([CodexRunResult(returncode=1, stdout="", stderr="boom")])
    _doc, failure, _metrics, _rejected = _run_one_role(
        runner, tmp_path, session_id="sess-plain-error"
    )
    assert failure is not None
    assert failure.reason == CODEX_ERROR


def test_run_codex_role_non_capacity_turn_failed_still_codex_error(
    tmp_path: Path,
) -> None:
    """The strongest #1836 regression case: a real (redacted) turn.failed
    capture that is not a capacity blip still parks as CODEX_ERROR."""
    runner = _SequencedRunner(
        [
            CodexRunResult(
                returncode=1, stdout=_audit_fixture("failed_turn.jsonl"), stderr=""
            )
        ]
    )
    _doc, failure, _metrics, _rejected = _run_one_role(
        runner, tmp_path, session_id="sess-failed-turn"
    )
    assert failure is not None
    assert failure.reason == CODEX_ERROR


def test_run_codex_role_capacity_phrasing_in_stderr_only_still_codex_error(
    tmp_path: Path,
) -> None:
    """#1836 is scoped to the parsed JSONL stream: unstructured stderr is not
    sniffed, so a capacity-shaped stderr with no turn.failed event keeps
    today's parking behavior rather than silently widening the override."""
    runner = _SequencedRunner(
        [
            CodexRunResult(
                returncode=1,
                stdout="",
                stderr="Selected model is at capacity. Please try a different model.",
            )
        ]
    )
    _doc, failure, _metrics, _rejected = _run_one_role(
        runner, tmp_path, session_id="sess-capacity-stderr"
    )
    assert failure is not None
    assert failure.reason == CODEX_ERROR


def test_rejected_lean_flag_is_not_retried_and_fails_loud(tmp_path: Path) -> None:
    """#1711 R9: a codex too old for ``--strict-config`` fails the role at once.

    ``_is_audit_flag_rejection`` retries only on ``--json`` / ``--ephemeral``,
    so the lean flags are never stripped: one runner call, ``codex_error``.
    """
    stderr = "error: unexpected argument '--strict-config' found"
    result = CodexRunResult(returncode=2, stdout="", stderr=stderr)
    assert _is_audit_flag_rejection(result) is False
    runner = _SequencedRunner([result])
    _doc, failure, _metrics, _rejected = _run_one_role(
        runner, tmp_path, session_id="sess-lean-skew"
    )
    assert len(runner.calls) == 1
    assert failure is not None
    assert failure.reason == CODEX_ERROR
    assert _bundle_file(
        "sess-lean-skew", "code-quality-reviewer", "nonzero_exit"
    ).exists()
    argv = runner.calls[0]["argv"]
    assert isinstance(argv, list)
    for flag in ("--strict-config", "--json", "--ephemeral"):
        assert flag in argv
    assert "--ignore-user-config" not in argv


# ---------------------------------------------------------------------------
# _run_codex_role — diagnostics persistence on failure (#1239)
# ---------------------------------------------------------------------------


class TestRunCodexRolePersistsDiagnostics:
    def test_persists_diagnostics_on_timeout(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True)]
        )
        _run_one_role(runner, tmp_path)
        path = _bundle_file("sess-diag", "code-quality-reviewer", "timeout")
        assert path.exists()
        failure = ExecutorFailure.model_validate_json(path.read_text())
        assert failure.category == "timeout"
        assert failure.executor_name == "codex"
        assert failure.reviewer_role == "Code Quality Reviewer"
        assert failure.session_id == "sess-diag"

    def test_persists_diagnostics_on_nonzero_exit(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [CodexRunResult(returncode=1, stdout="", stderr="boom")]
        )
        _run_one_role(runner, tmp_path)
        path = _bundle_file("sess-diag", "code-quality-reviewer", "nonzero_exit")
        assert path.exists()
        assert (
            ExecutorFailure.model_validate_json(path.read_text()).category
            == "nonzero_exit"
        )

    @pytest.mark.parametrize(
        ("output_content", "category"),
        [
            (None, "missing_output"),
            ("", "empty_output"),
            ("{not json", "invalid_json"),
            ('{"unexpected": "shape"}', "schema_mismatch"),
        ],
    )
    def test_persists_diagnostics_on_unparseable_output_variants(
        self, tmp_path: Path, output_content: str | None, category: str
    ) -> None:
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=0,
                    stdout="",
                    stderr="",
                    output_file_content=output_content,
                )
            ]
        )
        _run_one_role(runner, tmp_path)
        path = _bundle_file("sess-diag", "code-quality-reviewer", category)
        assert path.exists()
        assert (
            ExecutorFailure.model_validate_json(path.read_text()).category == category
        )

    def test_success_persists_document(self, tmp_path: Path) -> None:
        # #2094: every successful role run (ok/degraded/failed) now persists
        # the full parsed ReviewerFindingsDocument to the diagnostics bundle
        # -- this inverts the prior "success does not persist diagnostics"
        # assertion, which used to hold because only the failure branch wrote
        # anything to the bundle dir.
        runner = _SequencedRunner([_ok_result()])
        doc, failure, _metrics, _rejected = _run_one_role(runner, tmp_path)
        assert doc is not None
        assert failure is None
        path = _bundle_file("sess-diag", "code-quality-reviewer", "document")
        assert path.exists()
        assert ReviewerFindingsDocument.model_validate_json(path.read_text()) == doc

    def test_document_persist_write_failure_does_not_block_the_role(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        # #2094: _persist_codex_role_document never-raises -- an OSError
        # during the write is logged and swallowed, mirroring
        # cw.codex_fix_loop.snapshot._persist_cycle_snapshot's own never-raise
        # contract
        # (see test_cycle0_snapshot_write_failure_does_not_block_loop in
        # tests/test_codex_fix_loop.py).
        def _boom(*_a: object, **_k: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.codex_review._role_persist.atomic_write_text", _boom)
        runner = _SequencedRunner([_ok_result()])
        with caplog.at_level(logging.WARNING):
            doc, failure, _metrics, _rejected = _run_one_role(runner, tmp_path)
        assert doc is not None
        assert failure is None
        assert any("document persist failed" in r.getMessage() for r in caplog.records)
        # #2808: the log names its backend; codex's rendering is unchanged.
        assert any(
            r.getMessage().startswith(
                "codex review role 'Code Quality Reviewer' (session 'sess-diag') "
                "document persist failed"
            )
            for r in caplog.records
        )

    def test_secret_shaped_stderr_is_redacted_in_persisted_bundle(
        self, tmp_path: Path
    ) -> None:
        # Drives a secret-shaped string through the real production path
        # (_run_codex_role -> _persist_codex_role_diagnostics) rather than
        # unit-testing redact() in isolation, so a future call site that
        # forgets to route stderr through the ExecutorFailure validator would
        # be caught here.
        secret = "sk-" + "a" * 40
        runner = _SequencedRunner(
            [CodexRunResult(returncode=1, stdout="", stderr=f"boom: {secret}")]
        )
        _run_one_role(runner, tmp_path)
        path = _bundle_file("sess-diag", "code-quality-reviewer", "nonzero_exit")
        failure = ExecutorFailure.model_validate_json(path.read_text())
        assert secret not in failure.stderr_excerpt
        assert "<redacted>" in failure.stderr_excerpt


# ---------------------------------------------------------------------------
# _run_codex_role — writes an OpenAI strict-mode schema file (#1364)
# ---------------------------------------------------------------------------


class TestRunCodexRoleWritesStrictSchema:
    def test_schema_file_content_is_strict(self, tmp_path: Path) -> None:
        runner = _SequencedRunner([_ok_result()])
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        _run_codex_role(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            role="Code Quality Reviewer",
            prompt="p",
            model=None,
            reasoning_effort=None,
            timeout_seconds=None,
            scratch_dir=scratch,
            session_id="sess-strict",
        )
        schema_path = scratch / "code-quality-reviewer-schema.json"
        schema = json.loads(schema_path.read_text())

        assert schema["additionalProperties"] is False
        assert schema["$defs"]["Finding"]["additionalProperties"] is False
        assert schema["$defs"]["EscalationMetadata"]["additionalProperties"] is False

        nodes = [
            schema,
            schema["$defs"]["Finding"],
            schema["$defs"]["EscalationMetadata"],
        ]
        for node in nodes:
            assert set(node["required"]) == set(node["properties"].keys())


def test_run_codex_roles_scratch_dir_still_removed_after_persist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Even when a role failure triggers a diagnostics copy from the scratch dir,
    # run_codex_roles still removes the scratch dir before returning; the
    # persisted bundle (under a different tree) survives.
    fixed_uuid = uuid.UUID("33333333-3333-3333-3333-333333333333")
    monkeypatch.setattr("cw.codex_review._roles.uuid.uuid4", lambda: fixed_uuid)
    runner = _SequencedRunner([CodexRunResult(returncode=1, stdout="", stderr="boom")])
    run_codex_roles(
        runner=runner,
        worktree=guard_repo(tmp_path),
        owner=TEST_OWNER,
        roles=["Code Quality Reviewer"],
        prompts_by_role={"Code Quality Reviewer": "p"},
        model=None,
        reasoning_effort=None,
        wall_clock_budget_seconds=None,
        session_id="sess-scratch",
    )
    assert not (state_dir() / "codex-review" / fixed_uuid.hex).exists()
    assert _bundle_file(
        "sess-scratch", "code-quality-reviewer", "nonzero_exit"
    ).exists()


def test_duration_captured_without_extending_codex_run_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # CodexRunResult stays free of a duration attribute; the persisted
    # ExecutorFailure.duration_seconds is populated from a monotonic() delta.
    monkeypatch.setattr("cw.codex_review._roles.time.monotonic", _Clock([100.0, 105.5]))
    runner = _SequencedRunner([CodexRunResult(returncode=1, stdout="", stderr="boom")])
    _run_one_role(runner, tmp_path, session_id="sess-dur")
    result = runner._results[0]
    assert not hasattr(result, "duration")
    path = _bundle_file("sess-dur", "code-quality-reviewer", "nonzero_exit")
    failure = ExecutorFailure.model_validate_json(path.read_text())
    assert failure.duration_seconds == pytest.approx(5.5)


# ---------------------------------------------------------------------------
# _is_audit_flag_rejection — the narrow degrade-and-retry gate (#1710)
# ---------------------------------------------------------------------------


class TestIsAuditFlagRejection:
    @pytest.mark.parametrize(
        ("returncode", "timed_out", "stderr", "expected"),
        [
            # clap-style rejection naming --json
            (2, False, "error: unexpected argument '--json' found", True),
            # ...and naming --ephemeral
            (2, False, "error: unexpected argument '--ephemeral' found", True),
            # other marker phrasings still match
            (1, False, "unrecognized option '--json'", True),
            (1, False, "unknown argument: --ephemeral", True),
            # a clean exit is never a flag rejection, whatever stderr says
            (0, False, "error: unexpected argument '--json' found", False),
            # a timeout is never a flag rejection
            (-1, True, "error: unexpected argument '--json' found", False),
            # marker present but neither flag named -> not our rejection
            (2, False, "error: unrecognized argument '--wibble' found", False),
            # flag named but no rejection marker -> an ordinary failure that
            # happens to echo the argv back
            (1, False, "codex exec --json failed: upstream 500", False),
            (1, False, "", False),
        ],
    )
    def test_table(
        self, returncode: int, timed_out: bool, stderr: str, expected: bool
    ) -> None:
        result = CodexRunResult(
            returncode=returncode, stdout="", stderr=stderr, timed_out=timed_out
        )
        assert _is_audit_flag_rejection(result) is expected

    def test_marker_match_is_case_insensitive(self) -> None:
        result = CodexRunResult(
            returncode=2, stdout="", stderr="ERROR: Unexpected Argument '--json'"
        )
        assert _is_audit_flag_rejection(result) is True


# ---------------------------------------------------------------------------
# _is_model_capacity_error — the transient-reason override gate (#1836)
# ---------------------------------------------------------------------------


class TestIsModelCapacityError:
    def test_capacity_phrasing_matches(self) -> None:
        result = CodexRunResult(
            returncode=1,
            stdout=_audit_fixture("capacity_turn_failed.jsonl"),
            stderr="",
        )
        assert _is_model_capacity_error(result) is True

    def test_capacity_phrasing_is_case_insensitive(self) -> None:
        # Only the message is uppercased: codex's wire vocabulary ("type":
        # "turn.failed") is matched exactly, so uppercasing the whole stream
        # would test the event-name match, not the phrase match.
        stdout = (
            '{"type":"turn.failed","error":{"message":'
            '"SELECTED MODEL IS AT CAPACITY. PLEASE TRY A DIFFERENT MODEL."}}\n'
        )
        result = CodexRunResult(returncode=1, stdout=stdout, stderr="")
        assert _is_model_capacity_error(result) is True

    def test_unrelated_turn_failed_does_not_match(self) -> None:
        # A real (redacted) turn.failed capture that is NOT a capacity blip —
        # the sniff must be phrase-specific, not "any turn.failed".
        result = CodexRunResult(
            returncode=1, stdout=_audit_fixture("failed_turn.jsonl"), stderr=""
        )
        assert _is_model_capacity_error(result) is False

    def test_empty_stdout_does_not_match(self) -> None:
        result = CodexRunResult(returncode=1, stdout="", stderr="boom")
        assert _is_model_capacity_error(result) is False

    @pytest.mark.parametrize(
        ("returncode", "timed_out"),
        [
            # a clean exit is never a capacity failure, whatever stdout says
            (0, False),
            # a timeout is its own (already transient) reason — never
            # reclassified here, so CODEX_TIMEOUT keeps its meaning
            (-1, True),
        ],
    )
    def test_clean_exit_and_timeout_are_never_capacity_failures(
        self, returncode: int, timed_out: bool
    ) -> None:
        result = CodexRunResult(
            returncode=returncode,
            stdout=_audit_fixture("capacity_turn_failed.jsonl"),
            stderr="",
            timed_out=timed_out,
        )
        assert _is_model_capacity_error(result) is False

    def test_capacity_phrasing_outside_turn_failed_does_not_match(self) -> None:
        # The marker is read only off the terminal turn.failed event's
        # error.message — a reviewer document or log line that merely mentions
        # the phrase must never make a permanent failure look retry-eligible.
        stdout = (
            '{"type":"item.completed","item":{"id":"i0","type":"agent_message",'
            '"text":"the queue is at capacity"}}\n'
            '{"type":"turn.completed","usage":{"input_tokens":1}}\n'
        )
        result = CodexRunResult(returncode=1, stdout=stdout, stderr="")
        assert _is_model_capacity_error(result) is False


class TestRoleUsageLimit:
    """#4171: a role's usage limit and codex's message as its detail."""

    def test_a_usage_limit_role_carries_the_reason_and_message(
        self, tmp_path: Path
    ) -> None:
        runner = _SequencedRunner([usage_limit_result()])
        _doc, failure, _metrics, _rejected = _run_one_role(runner, tmp_path)
        assert failure is not None
        assert failure.reason == CODEX_USAGE_LIMIT
        assert failure.detail == USAGE_LIMIT_MESSAGE

    def test_parentheses_in_the_message_become_brackets(self, tmp_path: Path) -> None:
        message = "You\u2019ve hit your usage limit (plus plan). Try again later."
        runner = _SequencedRunner([usage_limit_result(message)])
        _doc, failure, _metrics, _rejected = _run_one_role(runner, tmp_path)
        assert failure is not None
        assert "(" not in failure.detail
        assert "[plus plan]" in failure.detail

    def test_a_capacity_role_carries_the_message(self, tmp_path: Path) -> None:
        stdout = _audit_fixture("capacity_turn_failed.jsonl")
        runner = _SequencedRunner([CodexRunResult(1, stdout, "")])
        _doc, failure, _metrics, _rejected = _run_one_role(runner, tmp_path)
        assert failure is not None
        assert failure.reason == CODEX_MODEL_CAPACITY
        assert failure.detail.startswith("Selected model is at capacity.")

    def test_a_timeout_with_a_message_carries_it(self, tmp_path: Path) -> None:
        stdout = _audit_fixture("failed_turn.jsonl")
        runner = _SequencedRunner([CodexRunResult(-1, stdout, "", timed_out=True)])
        _doc, failure, _metrics, _rejected = _run_one_role(runner, tmp_path)
        assert failure is not None
        assert failure.reason == "codex_timeout"
        assert failure.detail == "<redacted upstream error>"


# ---------------------------------------------------------------------------
# _input_too_large — the prompt-size reclassification (#2864)
# ---------------------------------------------------------------------------

_INPUT_TOO_LARGE_FIXTURE = "input_too_large_turn_failed.jsonl"
_SIZES_DETAIL = "actual_chars=1379349 max_chars=1048576"


class TestInputTooLarge:
    def test_size_rejection_stream_is_codex_input_too_large_with_sizes(
        self, tmp_path: Path
    ) -> None:
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=1,
                    stdout=_audit_fixture(_INPUT_TOO_LARGE_FIXTURE),
                    stderr="",
                )
            ]
        )
        doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-too-large"
        )
        assert doc is None
        assert failure is not None
        assert failure.reason == CODEX_INPUT_TOO_LARGE
        assert failure.detail == _SIZES_DETAIL

    def test_header_line_does_not_hide_the_terminal_message(self) -> None:
        message = _extract_terminal_error_message(
            _audit_fixture(_INPUT_TOO_LARGE_FIXTURE)
        )
        assert message == "input_too_large: actual_chars 1379349 > max_chars 1048576"

    def test_stderr_only_rejection_matches(self, tmp_path: Path) -> None:
        stderr = "error: input_too_large: actual_chars 1379349 > max_chars 1048576"
        runner = _SequencedRunner(
            [CodexRunResult(returncode=1, stdout="", stderr=stderr)]
        )
        _doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-too-large-stderr"
        )
        assert failure is not None
        assert failure.reason == CODEX_INPUT_TOO_LARGE
        assert failure.detail == _SIZES_DETAIL

    def test_marker_without_sizes_reclassifies_with_an_empty_detail(
        self, tmp_path: Path
    ) -> None:
        stdout = '{"type":"turn.failed","error":{"message":"input_too_large"}}\n'
        runner = _SequencedRunner(
            [CodexRunResult(returncode=1, stdout=stdout, stderr="")]
        )
        _doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-too-large-bare"
        )
        assert failure is not None
        assert failure.reason == CODEX_INPUT_TOO_LARGE
        assert failure.detail == ""

    def test_unrelated_nonzero_exit_stays_codex_error(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=1, stdout=_audit_fixture("failed_turn.jsonl"), stderr=""
                )
            ]
        )
        _doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-too-large-unrelated"
        )
        assert failure is not None
        assert failure.reason == CODEX_ERROR
        # #4171: a plain failure's detail is codex's own message.
        assert failure.detail == "<redacted upstream error>"

    def test_clean_exit_is_never_reclassified(self) -> None:
        """A reviewer document that mentions the phrase is not a rejection."""
        result = CodexRunResult(
            returncode=0,
            stdout=_audit_fixture(_INPUT_TOO_LARGE_FIXTURE),
            stderr="input_too_large",
            output_file_content=json.dumps(
                {
                    "reviewer_role": "Code Quality Reviewer",
                    "status": "ok",
                    "detail": "checked input_too_large handling",
                    "findings": [],
                }
            ),
        )
        assert _input_too_large(result) is None

    def test_timeout_is_never_reclassified(self) -> None:
        result = CodexRunResult(
            returncode=-1,
            stdout=_audit_fixture(_INPUT_TOO_LARGE_FIXTURE),
            stderr="input_too_large",
            timed_out=True,
        )
        assert _input_too_large(result) is None

    def test_raw_stdout_outside_turn_failed_is_not_searched(self) -> None:
        stdout = (
            '{"type":"item.completed","item":{"id":"i0","type":"agent_message",'
            '"text":"input_too_large: actual_chars 1 > max_chars 2"}}\n'
        )
        result = CodexRunResult(returncode=1, stdout=stdout, stderr="")
        assert _input_too_large(result) is None


# ---------------------------------------------------------------------------
# _run_codex_role — audit metrics + flag-rejection degrade-and-retry (#1710)
# ---------------------------------------------------------------------------


class TestRunCodexRoleAuditMetrics:
    def test_success_populates_metrics_from_jsonl_stdout(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [_ok_result(stdout=_audit_fixture("clean_with_command.jsonl"))]
        )
        doc, failure, metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-m1"
        )
        assert doc is not None
        assert failure is None
        assert metrics["thread_id"] == "<THREAD_ID>"
        assert metrics["terminal_event"] == "turn.completed"
        assert metrics["input_tokens"] == 26617
        assert metrics["tool_call_counts"]["command_execution"] == 1
        assert metrics["had_command_evidence"] is True

    def test_success_duration_populated_without_a_third_clock_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Success-path counterpart to
        # test_duration_captured_without_extending_codex_run_result: exactly two
        # monotonic() reads per _run_codex_role, same as before #1710.
        clock = _Clock([100.0, 107.25])
        monkeypatch.setattr("cw.codex_review._roles.time.monotonic", clock)
        runner = _SequencedRunner(
            [_ok_result(stdout=_audit_fixture("clean_no_tools.jsonl"))]
        )
        _doc, _failure, metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-m2"
        )
        assert metrics["duration_seconds"] == pytest.approx(7.25)

    def test_failure_branch_still_returns_metrics(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=1,
                    stdout=_audit_fixture("failed_turn.jsonl"),
                    stderr="boom",
                )
            ]
        )
        doc, failure, metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-m3"
        )
        assert doc is None
        assert failure is not None
        assert metrics["terminal_event"] == "turn.failed"
        assert metrics["thread_id"] == "<THREAD_ID>"

    def test_malformed_terminal_event_warns_with_role_and_session(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A first-call success whose JSONL was cut off: the warning lives in
        # _run_codex_role (it has role/session_id to attribute it), not in the
        # parser.
        runner = _SequencedRunner(
            [_ok_result(stdout=_audit_fixture("truncated_mid_command.jsonl"))]
        )
        with caplog.at_level(logging.WARNING):
            doc, failure, metrics, _rejected = _run_one_role(
                runner, tmp_path, session_id="sess-truncated"
            )
        assert doc is not None
        assert failure is None
        assert metrics["terminal_event"] == "item.completed"
        warnings = [
            r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
        ]
        assert any(
            "Code Quality Reviewer" in msg and "sess-truncated" in msg
            for msg in warnings
        ), warnings

    def test_healthy_terminal_event_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = _SequencedRunner(
            [_ok_result(stdout=_audit_fixture("clean_no_tools.jsonl"))]
        )
        with caplog.at_level(logging.WARNING):
            _run_one_role(runner, tmp_path, session_id="sess-clean")
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []


class TestRunCodexRoleFlagRejectionRetry:
    def test_retry_without_audit_flags_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = _Clock([100.0, 111.5])
        monkeypatch.setattr("cw.codex_review._roles.time.monotonic", clock)
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=2,
                    stdout="",
                    stderr="error: unexpected argument '--json' found",
                    output_file_content=None,
                ),
                _ok_result(),
            ]
        )
        doc, failure, metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-retry"
        )
        # (a) the role ultimately succeeded — a real document, no failure
        assert doc is not None
        assert failure is None
        # (b) exactly one retry, with the audit flags stripped
        assert len(runner.calls) == 2
        first_argv = runner.calls[0]["argv"]
        second_argv = runner.calls[1]["argv"]
        assert isinstance(first_argv, list)
        assert isinstance(second_argv, list)
        assert "--json" in first_argv
        assert "--ephemeral" in first_argv
        assert "--json" not in second_argv
        assert "--ephemeral" not in second_argv
        # the rest of the argv contract survives the strip
        assert second_argv[:2] == ["codex", "exec"]
        assert "--output-schema" in second_argv
        assert "-o" in second_argv
        # (c) no JSONL was produced on the retry -> all-default metrics
        assert metrics["thread_id"] is None
        assert metrics["terminal_event"] is None
        assert metrics["tool_call_counts"] == {}
        # (d) duration still comes from the single start/end monotonic() pair,
        # i.e. total wall time across BOTH invocations
        assert metrics["duration_seconds"] == pytest.approx(11.5)
        # (e) the role succeeded, so no *failure* diagnostics bundle was
        # written -- but #2094 persists the parsed document itself on every
        # success, retry or not.
        document_path = _bundle_file("sess-retry", "code-quality-reviewer", "document")
        assert document_path.exists()

    def test_retry_success_does_not_warn_about_missing_terminal_event(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # The retry's metrics["terminal_event"] is None too, but the argv no
        # longer carries --json, so the malformed-stream warning must not fire.
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=2,
                    stdout="",
                    stderr="error: unexpected argument '--ephemeral' found",
                ),
                _ok_result(),
            ]
        )
        with caplog.at_level(logging.WARNING):
            doc, _failure, metrics, _rejected = _run_one_role(
                runner, tmp_path, session_id="sess-retry-quiet"
            )
        assert doc is not None
        assert metrics["terminal_event"] is None
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []

    def test_unrelated_nonzero_exit_is_not_retried(self, tmp_path: Path) -> None:
        # Narrow flag-capability degrade, NOT a general retry-on-any-failure.
        runner = _SequencedRunner(
            [CodexRunResult(returncode=1, stdout="", stderr="some other codex error")]
        )
        doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-noretry"
        )
        assert len(runner.calls) == 1
        assert doc is None
        assert failure is not None
        assert failure.reason == CODEX_ERROR
        assert _bundle_file(
            "sess-noretry", "code-quality-reviewer", "nonzero_exit"
        ).exists()

    def test_timeout_is_not_retried(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True)]
        )
        _doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-noretry-timeout"
        )
        assert len(runner.calls) == 1
        assert failure is not None
        assert failure.reason == CODEX_TIMEOUT

    def test_spawn_error_is_not_retried(self, tmp_path: Path) -> None:
        # _classify_codex_failure returns "spawn_error", not "nonzero_exit",
        # so the retry gate never opens even though stderr could match.
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=127,
                    stdout="",
                    stderr="codex: command not found",
                )
            ]
        )
        _doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-noretry-spawn"
        )
        assert len(runner.calls) == 1
        assert failure is not None
        assert _bundle_file(
            "sess-noretry-spawn", "code-quality-reviewer", "spawn_error"
        ).exists()

    def test_failed_retry_falls_through_to_the_normal_failure_path(
        self, tmp_path: Path
    ) -> None:
        # The retry's result becomes THE result: classification and the
        # persisted argv both reflect the second invocation.
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=2,
                    stdout="",
                    stderr="error: unexpected argument '--json' found",
                ),
                CodexRunResult(returncode=1, stdout="", stderr="still broken"),
            ]
        )
        doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-retry-fail"
        )
        assert len(runner.calls) == 2
        assert doc is None
        assert failure is not None
        assert failure.reason == CODEX_ERROR
        path = _bundle_file("sess-retry-fail", "code-quality-reviewer", "nonzero_exit")
        persisted = ExecutorFailure.model_validate_json(path.read_text())
        # argv was reassigned in place, so diagnostics name what actually ran.
        assert "--json" not in persisted.argv_sanitized
        assert "--ephemeral" not in persisted.argv_sanitized
        assert "still broken" in persisted.stderr_excerpt


# ---------------------------------------------------------------------------
# _run_codex_with_audit_degrade — the shared degrade-and-retry (#3432)
# ---------------------------------------------------------------------------

_FLAG_REJECTED = "error: unexpected argument '--json' found"
_DEGRADE_ARGV = ["codex", "exec", "--json", "--ephemeral", "-o", "out.json"]


def _degrade(
    runner: _SequencedRunner, tmp_path: Path
) -> tuple[CodexRunResult, list[str]]:
    repo = guard_repo(tmp_path)
    return _run_codex_with_audit_degrade(
        runner,
        repo,
        list(_DEGRADE_ARGV),
        30,
        "prompt",
        guard=TEST_OWNER.guard(repo, "test-role"),
    )


class TestRunCodexWithAuditDegrade:
    def test_a_rejection_retries_with_the_flags_stripped_and_returns_that_argv(
        self, tmp_path: Path
    ) -> None:
        runner = _SequencedRunner([CodexRunResult(2, "", _FLAG_REJECTED), _ok_result()])

        result, argv = _degrade(runner, tmp_path)

        assert result.returncode == 0
        assert argv == ["codex", "exec", "-o", "out.json"]
        assert runner.calls[1]["argv"] == argv
        assert runner.calls[0]["stdin"] == runner.calls[1]["stdin"] == "prompt"

    def test_a_second_rejection_is_not_retried_a_third_time(
        self, tmp_path: Path
    ) -> None:
        runner = _SequencedRunner(
            [
                CodexRunResult(2, "", _FLAG_REJECTED),
                CodexRunResult(2, "", _FLAG_REJECTED),
            ]
        )

        result, _argv = _degrade(runner, tmp_path)

        assert len(runner.calls) == 2
        assert result.returncode == 2

    def test_an_ordinary_nonzero_exit_is_not_retried(self, tmp_path: Path) -> None:
        runner = _SequencedRunner([CodexRunResult(1, "", "some other codex error")])

        _result, argv = _degrade(runner, tmp_path)

        assert len(runner.calls) == 1
        assert argv == _DEGRADE_ARGV

    def test_a_timeout_is_not_retried(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [CodexRunResult(-1, "", _FLAG_REJECTED, timed_out=True)]
        )

        _degrade(runner, tmp_path)

        assert len(runner.calls) == 1

    def test_a_spawn_error_naming_an_audit_flag_is_not_retried(
        self, tmp_path: Path
    ) -> None:
        runner = _SequencedRunner(
            [CodexRunResult(127, "", "codex: command not found; " + _FLAG_REJECTED)]
        )

        _result, argv = _degrade(runner, tmp_path)

        assert len(runner.calls) == 1
        assert argv == _DEGRADE_ARGV


# ---------------------------------------------------------------------------
# _parse_codex_output — parse once, classify on failure (#3432)
# ---------------------------------------------------------------------------


class TestParseCodexOutput:
    def test_valid_content_returns_the_model(self) -> None:
        content = _ok_result().output_file_content

        model, category = _parse_codex_output(
            content, validator=ReviewerFindingsDocument.model_validate
        )

        assert isinstance(model, ReviewerFindingsDocument)
        assert category is None

    @pytest.mark.parametrize(
        ("content", "category"),
        [
            (None, "missing_output"),
            ("", "empty_output"),
            ("  \n", "empty_output"),
            ("{not json", "invalid_json"),
            ('{"status": "ok"}', "schema_mismatch"),
            ("[" * 10_000 + "0" + "]" * 10_000, "invalid_json"),
        ],
        ids=["missing", "empty", "whitespace", "invalid-json", "schema", "deep"],
    )
    def test_unusable_content_returns_no_model_and_the_category(
        self, content: str | None, category: str
    ) -> None:
        model, got = _parse_codex_output(
            content, validator=ReviewerFindingsDocument.model_validate
        )

        assert model is None
        assert got == category
        assert (
            _classify_codex_output(
                content, validator=ReviewerFindingsDocument.model_validate
            )
            == category
        )

    def test_a_validator_recursion_error_is_invalid_json(self) -> None:
        def _recurse(_data: object) -> object:
            raise RecursionError

        assert _parse_codex_output("{}", validator=_recurse) == (None, "invalid_json")


# ---------------------------------------------------------------------------
# Per-finding schema tolerance and the residual discard tally (#2029)
# ---------------------------------------------------------------------------


def _invalid_finding_payload(severity: str = "MUST_FIX") -> dict[str, object]:
    """A raw codex finding payload with ``evidence`` removed (#2029).

    Takes only ``severity`` rather than a generic ``**overrides`` splat:
    ``_finding_payload``'s parameters are not uniformly typed (``line_start``
    is ``int | None``), so a splat that mypy cannot narrow would type-error on
    the call rather than on the offending argument.
    """
    return _without_evidence(_finding_payload(severity=severity))


class TestRunCodexRoleSchemaInvalidFindings:
    def test_sibling_findings_survive_one_invalid_finding(self, tmp_path: Path) -> None:
        runner = _SequencedRunner(
            [
                _ok_result(
                    findings=[
                        _finding_payload(summary="kept one"),
                        _invalid_finding_payload(severity="NIT"),
                        _finding_payload(severity="DEBT", summary="kept two"),
                    ]
                )
            ]
        )
        doc, failure, _metrics, rejected = _run_one_role(
            runner, tmp_path, session_id="sess-2029-partial"
        )

        assert failure is None
        assert doc is not None
        assert [f.summary for f in doc.findings] == ["kept one", "kept two"]
        assert [r.reason for r in rejected] == ["schema_invalid"]
        assert rejected[0].reviewer_role == "Code Quality Reviewer"
        # A partially-rescued document is a SUCCESS, not a failure — no
        # *failure* diagnostics bundle is persisted for it, but #2094
        # persists the (rescued) parsed document itself.
        document_path = _bundle_file(
            "sess-2029-partial", "code-quality-reviewer", "document"
        )
        assert document_path.exists()

    def test_structural_failure_tallies_the_discarded_findings(
        self, tmp_path: Path
    ) -> None:
        # No `reviewer_role` key at all: the document cannot be built even with
        # per-finding tolerance applied, so this is the residual whole-document
        # discard the ReviewerRunFailure tally exists to make visible.
        payload = json.dumps(
            {
                "status": "ok",
                "detail": "reviewed",
                "findings": [
                    _finding_payload(severity="MUST_FIX"),
                    _finding_payload(severity="NIT"),
                    _finding_payload(severity="NIT"),
                ],
            }
        )
        runner = _SequencedRunner(
            [
                CodexRunResult(
                    returncode=0, stdout="", stderr="", output_file_content=payload
                )
            ]
        )
        doc, failure, _metrics, rejected = _run_one_role(
            runner, tmp_path, session_id="sess-2029-structural"
        )

        assert doc is None
        assert rejected == []
        assert failure is not None
        assert failure.reason == CODEX_REVIEW_UNPARSEABLE
        assert failure.discarded_finding_count == 3
        assert failure.discarded_finding_severities == {"MUST_FIX": 1, "NIT": 2}

    def test_non_schema_failure_carries_no_discard_tally(self, tmp_path: Path) -> None:
        # A timeout never produced an output document, so there is nothing to
        # tally — "no telemetry" and "telemetry showing nothing" differ.
        runner = _SequencedRunner(
            [CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True)]
        )
        _doc, failure, _metrics, _rejected = _run_one_role(
            runner, tmp_path, session_id="sess-2029-timeout"
        )

        assert failure is not None
        assert failure.reason == CODEX_TIMEOUT
        assert failure.discarded_finding_count == 0
        assert failure.discarded_finding_severities == {}


class TestRunCodexRolesAggregatesPreValidationRejects:
    def test_rejects_are_aggregated_across_roles_in_role_order(
        self, tmp_path: Path
    ) -> None:
        runner = _SequencedRunner(
            [
                _ok_result(
                    role="Code Quality Reviewer",
                    findings=[
                        _invalid_finding_payload(severity="NIT"),
                        _finding_payload(),
                    ],
                ),
                _ok_result(
                    role="SysAdmin Reviewer",
                    findings=[_invalid_finding_payload(severity="DEBT")],
                ),
            ]
        )
        docs, failures, _metrics, pre_rejected = run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer", "SysAdmin Reviewer"],
            prompts_by_role={
                "Code Quality Reviewer": "p1",
                "SysAdmin Reviewer": "p2",
            },
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-2029-agg",
        )

        assert len(docs) == 2
        assert failures == []
        assert [r.reviewer_role for r in pre_rejected] == [
            "Code Quality Reviewer",
            "SysAdmin Reviewer",
        ]
        assert all(r.reason == "schema_invalid" for r in pre_rejected)

    def test_clean_roster_aggregates_an_empty_reject_list(self, tmp_path: Path) -> None:
        runner = _SequencedRunner([_ok_result(findings=[_finding_payload()])])
        _docs, _failures, _metrics, pre_rejected = run_codex_roles(
            runner=runner,
            worktree=guard_repo(tmp_path),
            owner=TEST_OWNER,
            roles=["Code Quality Reviewer"],
            prompts_by_role={"Code Quality Reviewer": "p1"},
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id="s-2029-clean",
        )

        assert pre_rejected == []


class TestRoleBudget:
    """The shared per-role deadline arithmetic both review lanes use (#2817)."""

    def test_no_deadline_is_never_exhausted(self) -> None:
        assert _role_budget(None) == _RoleBudget(exhausted=False, timeout_seconds=None)

    def test_remaining_at_the_floor_is_exhausted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.codex_review._roles.time.monotonic", lambda: 100.0)
        budget = _role_budget(100.0 + _MIN_ROLE_TIMEOUT_SECONDS)
        assert budget == _RoleBudget(exhausted=True, timeout_seconds=None)

    @pytest.mark.parametrize(("remaining", "expected"), [(30.5, 30), (500.9, 500)])
    def test_live_remaining_truncates_to_whole_seconds(
        self, monkeypatch: pytest.MonkeyPatch, remaining: float, expected: int
    ) -> None:
        monkeypatch.setattr("cw.codex_review._roles.time.monotonic", lambda: 0.0)
        assert _role_budget(remaining) == _RoleBudget(
            exhausted=False, timeout_seconds=expected
        )

    def test_role_deadline_without_a_budget_is_none(self) -> None:
        assert _role_deadline(None) is None

    def test_role_deadline_offsets_the_clock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("cw.codex_review._roles.time.monotonic", lambda: 42.5)
        assert _role_deadline(60) == 102.5


# ---------------------------------------------------------------------------
# The read-only turn guard around each role (#4249)
# ---------------------------------------------------------------------------


class _WritingRunner(_SequencedRunner):
    """Queued results; the call numbers in *write_on* first edit the repo."""

    def __init__(
        self, results: list[CodexRunResult], repo: Path, write_on: set[int]
    ) -> None:
        super().__init__(results)
        self._repo = repo
        self._write_on = write_on

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        if len(self.calls) in self._write_on:
            (self._repo / "stray.txt").write_text("wrote\n", encoding="utf-8")
        return super().run(worktree, argv, timeout_seconds, stdin=stdin)


def _roles_run(
    runner: _SequencedRunner, worktree: Path, roles: list[str]
) -> tuple[
    list[ReviewerFindingsDocument],
    list[ReviewerRunFailure],
    dict[str, ReviewerRunMetrics],
    list[RejectedFinding],
]:
    return run_codex_roles(
        runner=runner,
        worktree=worktree,
        owner=TEST_OWNER,
        roles=roles,
        prompts_by_role={role: f"review as {role}" for role in roles},
        model=None,
        reasoning_effort=None,
        wall_clock_budget_seconds=None,
        session_id="sess-guard",
    )


class TestReadOnlyGuard:
    def test_a_role_that_writes_is_refused_restored_and_stops_the_loop(
        self, tmp_path: Path
    ) -> None:
        repo = guard_repo(tmp_path)
        runner = _WritingRunner([_ok_result(), _ok_result()], repo, write_on={0})

        docs, failures, metrics, _rejected = _roles_run(
            runner, repo, ["Code Quality Reviewer", "Security Reviewer"]
        )

        assert docs == []
        [failure] = failures
        assert failure.role == "Code Quality Reviewer"
        assert failure.reason == READ_ONLY_ROLE_WROTE
        assert "stray.txt" in failure.detail
        assert len(runner.calls) == 1
        assert not (repo / "stray.txt").exists()
        assert "Code Quality Reviewer" in metrics
        bundle = diagnostics_bundle_dir("sess-guard")
        assert not list(bundle.glob("code-quality-reviewer-document-*.json"))

    def test_both_audit_attempts_share_one_before_snapshot(
        self, tmp_path: Path
    ) -> None:
        """A write by the rejected first attempt is not pre-existing to the retry."""
        repo = guard_repo(tmp_path)
        runner = _WritingRunner(
            [CodexRunResult(2, "", _FLAG_REJECTED), _ok_result()], repo, write_on={0}
        )

        with pytest.raises(ReadOnlyTurnRefusedError):
            _run_codex_with_audit_degrade(
                runner,
                repo,
                list(_DEGRADE_ARGV),
                30,
                "prompt",
                guard=TEST_OWNER.guard(repo, "test-role"),
            )

        assert len(runner.calls) == 2

    def test_an_unreadable_before_state_does_not_launch(self, tmp_path: Path) -> None:
        plain = tmp_path / "not-a-repo"
        plain.mkdir()
        runner = _SequencedRunner([_ok_result()])

        docs, failures, _metrics, _rejected = _roles_run(
            runner, plain, ["Code Quality Reviewer"]
        )

        assert docs == []
        [failure] = failures
        assert failure.reason == "codex_error"
        assert failure.detail == SNAPSHOT_FAILED
        assert runner.calls == []
