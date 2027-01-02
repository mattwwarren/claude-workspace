"""The one-turn codex engine round, a skill with no manifest (#4332, RFC 0025 A1).

Drives ``cw.codex_review._engine_round.run_engine_pass`` over a real tmp git
repo whose default branch carries an engine skill with no ``cw-engine.json``.
The codex turn runs the skill, the skill writes ``summary.json`` itself (the
stub engine stands in for it inside the guarded turn), and cw only validates it.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self
from unittest.mock import patch

import pytest

from cw.codex_review._roles import _role_message_detail
from cw.codex_runner import _AUDIT_ARGV_FLAGS, CodexRunResult, RealCodexRunner
from cw.codex_usage import UsageAccumulator
from cw.config import state_dir
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.models.review_engine_summary import REVIEW_ENGINE_SUMMARY_SCHEMA_VERSION
from cw.models.usage import UsageStage
from cw.posted_comments import claimed_ids
from cw.read_only_guard import READ_ONLY_ROLE_WROTE
from cw.review_engine.constants import (
    ENGINE_ARGS_PREFIX,
    ENGINE_PREAMBLE,
    ENGINE_ROLE,
    ENGINE_SKILL_INSTRUCTION,
    FRICTION,
    EngineRoundFailure,
)
from cw.review_engine.materialize import engine_paths
from cw.review_engine.prior import DELTA_INSTRUCTIONS, round_input_path
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE, CW_POSTS_RULE
from tests._review_engine_helpers import (
    EngineRepo,
    StubEngine,
    engine_finding,
    make_engine_repo,
    make_summary,
    summary_bytes,
)
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.engine_round_helpers import (
    ENGINE_ROUND_LOGGER,
    ROUND_ID,
    blocked_details,
    engine_report,
    inputs_for,
    run_pass,
    seed_delta_round,
    spec_for,
)
from tests._shared.git_repos import git_in
from tests._tool_fakes import ScriptedCodexRunner, codex_usage_stdout, stdin_contains

if TYPE_CHECKING:
    from collections.abc import Callable


_FIXTURES = Path(__file__).parent / "fixtures" / "codex_audit_events"
_CAPACITY_STDOUT = (_FIXTURES / "capacity_turn_failed.jsonl").read_text(
    encoding="utf-8"
)
_TOO_LARGE_STDOUT = (_FIXTURES / "input_too_large_turn_failed.jsonl").read_text(
    encoding="utf-8"
)
_MUST_FIX = engine_finding("MUST_FIX", rule_id="security.injection")
_BASE_ARGV = ["codex", "exec", "--json", "--ephemeral"]
_PINNED_ARGV = [*_BASE_ARGV, "-c", "model_reasoning_effort=high", "-m", "gpt-x"]


@pytest.fixture
def skill_repo(make_git_repo: Callable[..., Path]) -> EngineRepo:
    """The engine skill with no ``cw-engine.json`` on the default branch."""
    return make_engine_repo(make_git_repo, name="turn-repo")


def _turn(
    repo: EngineRepo,
    summary: dict[str, object] | bytes | None = None,
    *,
    round_id: str = ROUND_ID,
    exit_code: int = 0,
    mutate: bool = False,
    skip: bool = False,
    output: str | None = "auto",
) -> Callable[[list[str], str | None], CodexRunResult]:
    """A turn that, like the skill, writes the summary file while it runs."""

    def _reply(_argv: list[str], _stdin: str | None) -> CodexRunResult:
        path = StubEngine(repo).run(round_id, summary, mutate=mutate, skip=skip)
        content = engine_report(repo, path) if output == "auto" else output
        return CodexRunResult(exit_code, "", "", output_file_content=content)

    return _reply


def _runner(
    reply: Callable[[list[str], str | None], CodexRunResult] | CodexRunResult,
) -> ScriptedCodexRunner:
    return ScriptedCodexRunner().add(stdin_contains(ENGINE_PREAMBLE), reply)


def _stdin(runner: ScriptedCodexRunner) -> str:
    (call,) = runner.calls
    return str(call["stdin"])


def _argv(runner: ScriptedCodexRunner) -> list[str]:
    """The argv of the one turn *runner* answered."""
    (call,) = runner.calls
    argv = call["argv"]
    assert isinstance(argv, list)
    return [str(arg) for arg in argv]


def _summary_file(repo: EngineRepo, round_id: str = ROUND_ID) -> Path:
    return engine_paths(repo.worktree, round_id).summary_path


class TestOneTurnRound:
    def test_private_evidence(
        self, skill_repo: EngineRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.codex_runner import engine_tmpdir

        monkeypatch.setenv("TMPDIR", str(skill_repo.worktree))

        def skill(argv: list[str], stdin: str | None) -> CodexRunResult:
            scratch = Path(argv[-1])
            # Like the role launcher, share files across Snap's private /tmp.
            assert scratch.parent == (state_dir() / "codex-review").resolve()
            schema = Path(argv[argv.index("--output-schema") + 1])
            assert schema.parent == scratch
            assert Path(argv[argv.index("-o") + 1]).parent == scratch
            document = json.loads(schema.read_bytes())
            assert document["additionalProperties"] is False
            assert set(document["required"]) == {
                "reviewed_sha",
                "ticket_read_error",
                "summary_sha256",
                "posted_comment_ids",
                "post_failure_reason",
            }
            assert scratch == engine_tmpdir.get()
            assert stdin
            assert f"scratch_dir={scratch}" in stdin
            assert scratch.stat().st_mode & 0o777 == 0o700
            assert not scratch.is_relative_to(skill_repo.worktree.resolve())
            evidence = scratch / "head"
            child = RealCodexRunner().run(
                skill_repo.worktree,
                [
                    sys.executable,
                    "-c",
                    "import tempfile, pathlib, sys; "
                    "(pathlib.Path(tempfile.gettempdir()) / 'head')"
                    ".write_text(sys.argv[1])",
                    skill_repo.head,
                ],
                10,
            )
            assert child.returncode == 0
            summary = make_summary(head_sha=evidence.read_text())
            evidence.unlink()
            return _turn(skill_repo, summary)(argv, stdin)

        runner = _runner(skill)
        assert run_pass(skill_repo, runner).result.status == "stage_complete"
        assert engine_tmpdir.get() is None
        assert not Path(_argv(runner)[-1]).exists()

    def test_scratch_rejects_state_link_into_checkout(
        self, skill_repo: EngineRepo
    ) -> None:
        (state_dir() / "codex-review").symlink_to(skill_repo.worktree)
        runner = _runner(_turn(skill_repo))
        assert (
            blocked_details(run_pass(skill_repo, runner), retry=False)
            == "engine_turn_failed: engine_scratch_unavailable"
        )
        assert not runner.calls

    def test_scratch_unavailable(
        self, skill_repo: EngineRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import tempfile

        class _Unavailable(tempfile.TemporaryDirectory[str]):
            def __new__(cls, *_args: object, **kwargs: object) -> Self:
                if kwargs.get("prefix") == "cw-engine-":
                    raise PermissionError
                return super().__new__(cls)

        monkeypatch.setattr(tempfile, "TemporaryDirectory", _Unavailable)
        runner = _runner(_turn(skill_repo))
        assert (
            blocked_details(run_pass(skill_repo, runner), retry=False)
            == "engine_turn_failed: engine_scratch_unavailable"
        )
        assert not runner.calls

    def test_schema_write_failure_cleans_up_without_launch(
        self, skill_repo: EngineRepo, tmp_path: Path
    ) -> None:
        import tempfile

        scratch = tempfile.TemporaryDirectory(dir=tmp_path)
        directory = Path(scratch.name)
        (directory / "schema.json").mkdir()
        runner = _runner(_turn(skill_repo))
        with patch(
            "cw.codex_review._engine_turn._private_scratch", return_value=scratch
        ):
            outcome = run_pass(skill_repo, runner)
        assert (
            blocked_details(outcome, retry=False)
            == "engine_turn_failed: engine_scratch_unavailable"
        )
        assert not directory.exists()
        assert not runner.calls

    def test_one_turn_validates_the_summary_the_skill_wrote(
        self, skill_repo: EngineRepo
    ) -> None:
        runner = _runner(_turn(skill_repo))

        outcome = run_pass(skill_repo, runner)

        assert len(runner.calls) == 1
        assert outcome.result.status == "stage_complete"
        assert outcome.verdict is not None
        assert outcome.verdict.blocking is False
        assert [r.reviewer_role for r in outcome.verdict.agents_run] == [ENGINE_ROLE]
        assert outcome.prepared is not None
        assert not outcome.prepared.roles
        written = _summary_file(skill_repo).read_bytes()
        assert written == summary_bytes(make_summary(head_sha=skill_repo.head))

    def test_the_prompt_is_the_preamble_the_instruction_and_the_args_line(
        self, skill_repo: EngineRepo
    ) -> None:
        runner = _runner(_turn(skill_repo))

        run_pass(skill_repo, runner)

        paths = engine_paths(skill_repo.worktree, ROUND_ID)
        skill_md = (paths.skill_dir / "SKILL.md").resolve()
        version = REVIEW_ENGINE_SUMMARY_SCHEMA_VERSION
        args_line = (
            f"{ENGINE_ARGS_PREFIX} schema_version={version} "
            f"head_sha={skill_repo.head} "
            f"summary_path={paths.summary_path.resolve()} "
            f"base_dir={paths.skill_dir.resolve()}"
        )
        prompt = _stdin(runner)
        inline = (
            f"{ENGINE_PREAMBLE}\n\n"
            f"{ENGINE_SKILL_INSTRUCTION.format(skill_md=skill_md)}\n\n"
            f"scratch_dir={_argv(runner)[-1]}\n\n"
            f"{args_line}"
        )
        order = [
            "Read the ticket body",
            "cw ticket snapshot",
            inline,
            "cw review engine preview",
            "## Posting",
            CODEX_SESSION_POSTS_RULE,
            "cw post-comment",
            "## Answer",
        ]
        positions = [prompt.index(part) for part in order]
        assert positions == sorted(positions)
        assert (
            f"--round-id {ROUND_ID} --expect-head {skill_repo.head} --skill repo-review"
            in prompt
        )
        assert "On rejection skip Posting entirely" in prompt
        assert "## Posting (only after a successful preview)" in prompt
        assert "summary_sha256" in prompt
        assert "--posted-id" in prompt
        assert "post anything" in _stdin(runner)
        assert CW_POSTS_RULE not in _stdin(runner)

    @pytest.mark.parametrize(
        ("model", "effort", "expected"),
        [(None, None, _BASE_ARGV), ("gpt-x", "high", _PINNED_ARGV)],
        ids=["unpinned", "pinned"],
    )
    def test_the_argv_carries_schema_and_output(
        self,
        skill_repo: EngineRepo,
        model: str | None,
        effort: str | None,
        expected: list[str],
    ) -> None:
        runner = _runner(_turn(skill_repo))
        inputs = dataclasses.replace(
            inputs_for(skill_repo, runner), model=model, reasoning_effort=effort
        )

        run_pass(skill_repo, runner, inputs=inputs)

        argv = _argv(runner)
        scratch = Path(argv[-1])
        prefix = expected.index("-m") if model else len(expected)
        assert argv[:-1] == [
            *expected[:prefix],
            "--output-schema",
            str(scratch / "schema.json"),
            "-o",
            str(scratch / "output.json"),
            *expected[prefix:],
            "--add-dir",
        ]
        assert set(_AUDIT_ARGV_FLAGS) <= set(expected)

    @pytest.mark.parametrize("github", [True, False])
    def test_github_and_unset_read_bindings(
        self, skill_repo: EngineRepo, github: bool
    ) -> None:
        from tests._shared.cli_preflight import _write_tracker_config

        runner = _runner(_turn(skill_repo))
        inputs = inputs_for(skill_repo, runner)
        assert inputs.session_round is not None
        if github:
            root = skill_repo.worktree.parent / "github"
            root.mkdir()
            _write_tracker_config(root, "github-issues")
            inputs.session_round.client.workspace_path = root
        run_pass(skill_repo, runner, inputs=inputs)
        prompt = _stdin(runner)
        fields = "title,body,comments" if github else "title,body,comments,url"
        assert f"gh issue view {skill_repo.ticket} --json {fields}`" in prompt
        assert "When the tracker is GitHub, or unset" in prompt

    def test_audit_fallback_keeps_report_paths(self, skill_repo: EngineRepo) -> None:
        def reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            if "--ephemeral" in argv:
                return CodexRunResult(
                    2, "", "error: unexpected argument '--ephemeral' found"
                )
            return _turn(skill_repo)(argv, stdin)

        runner = _runner(reply)
        assert run_pass(skill_repo, runner).result.status == "stage_complete"
        first, second = runner.calls
        assert first["stdin"] == second["stdin"]
        argv = first["argv"]
        assert isinstance(argv, list)
        assert second["argv"] == [arg for arg in argv if arg not in _AUDIT_ARGV_FLAGS]

    def test_the_turn_runs_in_the_worktree_under_the_wall_clock_budget(
        self, skill_repo: EngineRepo
    ) -> None:
        runner = _runner(_turn(skill_repo))
        inputs = inputs_for(skill_repo, runner, wall_clock_budget_seconds=123)

        run_pass(skill_repo, runner, inputs=inputs)

        (call,) = runner.calls
        assert call["timeout"] == 123
        assert call["cwd"] == skill_repo.worktree

    def test_a_must_fix_summary_blocks_with_an_engine_finding(
        self, skill_repo: EngineRepo
    ) -> None:
        runner = _runner(_turn(skill_repo, make_summary([_MUST_FIX])))

        outcome = run_pass(skill_repo, runner)

        assert outcome.verdict is not None
        assert outcome.verdict.blocking is True
        assert [f.rule_id for f in outcome.verdict.must_fix] == ["security.injection"]
        assert outcome.verdict.must_fix[0].source == "engine"

    def test_a_second_pass_is_a_delta_with_one_turn_each(
        self, skill_repo: EngineRepo
    ) -> None:
        criteria = [{"id": "ac-1", "status": "PASS", "evidence": None}]
        first_runner = _runner(
            _turn(skill_repo, make_summary([_MUST_FIX], acceptance=criteria))
        )
        first = run_pass(skill_repo, first_runner)
        moved = seed_delta_round(skill_repo, first)

        second_runner = _runner(
            _turn(moved, make_summary(acceptance=criteria), round_id="next")
        )
        second = run_pass(moved, second_runner, cycle=1, round_id="next")

        assert len(first_runner.calls) == 1
        assert len(second_runner.calls) == 1
        assert second.verdict is not None
        checkpoint = second.verdict.engine_review
        assert checkpoint is not None
        assert checkpoint.basis.mode == "delta"
        assert checkpoint.basis.prior_head == skill_repo.head
        path = round_input_path(engine_paths(moved.worktree, "next").round_dir)
        setup = json.loads(path.read_bytes())
        assert setup["acceptance_ids"] == ["ac-1"]
        assert setup["basis"]["prior_head"] == skill_repo.head
        assert (
            f"\n\nRead the CW review input at {str(path)!r}. {DELTA_INSTRUCTIONS}"
        ) in _stdin(second_runner)

    def test_a_command_layout_skill_runs_the_same_way(
        self, make_git_repo: Callable[..., Path]
    ) -> None:
        repo = make_engine_repo(
            make_git_repo, layout=".claude/commands", name="turn-command-repo"
        )
        runner = _runner(_turn(repo))

        outcome = run_pass(repo, runner)

        assert outcome.result.status == "stage_complete"
        assert len(runner.calls) == 1

    def test_the_turn_is_recorded_as_the_engine_turn_stage(
        self, skill_repo: EngineRepo
    ) -> None:
        acc = UsageAccumulator("s-engine", "T-turn", {})
        reply = _turn(skill_repo)

        def _with_usage(argv: list[str], stdin: str | None) -> CodexRunResult:
            return dataclasses.replace(
                reply(argv, stdin),
                stdout=codex_usage_stdout(input_tokens=500, output_tokens=50),
            )

        scripted = _runner(_with_usage)
        recording = acc.recording_runner(UsageStage.REVIEW_ROLE, scripted)
        inputs = dataclasses.replace(inputs_for(skill_repo, scripted), runner=recording)

        run_pass(skill_repo, scripted, inputs=inputs)

        snapshot = acc.snapshot()
        assert snapshot is not None
        assert list(snapshot.usage.by_stage) == [UsageStage.ENGINE_TURN]
        assert snapshot.usage.by_stage[UsageStage.ENGINE_TURN].input_tokens == 500

    def test_the_round_logs_zero_roles(
        self, skill_repo: EngineRepo, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=ENGINE_ROUND_LOGGER):
            spec = spec_for(skill_repo)
            spec.mode = "skill"
            run_pass(skill_repo, _runner(_turn(skill_repo)), spec=spec)

        (info,) = [
            r.getMessage() for r in caplog.records if r.name == ENGINE_ROUND_LOGGER
        ]
        assert "roles=0" in info


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("reviewed_sha", "wrong"),
        ("reviewed_sha", 123),
        ("reviewed_sha", "omit"),
        ("ticket_read_error", True),
        ("ticket_read_error", "omit"),
        ("summary_sha256", None),
        ("summary_sha256", "omit"),
        ("summary_sha256", 42),
        ("summary_sha256", "B" * 64),
        ("summary_sha256", "1" * 63),
        ("summary_sha256", "1" * 64),
        ("status", "stage_complete"),
        ("documents", []),
    ],
)
def test_bad_report_salvages_only_delivery(
    skill_repo: EngineRepo, field: str, value: object
) -> None:
    report = json.loads(
        engine_report(
            skill_repo,
            StubEngine(skill_repo).run(ROUND_ID),
            posted_comment_ids=["IC_partial", "", "IC_partial"],
            post_failure_reason="part two failed",
        )
    )
    if value == "omit":
        del report[field]
    else:
        report[field] = value
    runner = _runner(_turn(skill_repo, output=json.dumps(report)))
    inputs = inputs_for(skill_repo, runner)
    result = run_pass(skill_repo, runner, inputs=inputs)
    assert (
        blocked_details(result, retry=False)
        == "engine_turn_failed: codex_review_unparseable"
    )
    assert inputs.session_round is not None
    assert inputs.session_round.posts.ids == ["IC_partial"]
    assert inputs.session_round.posts.failures == ["part two failed"]
    assert result.verdict is None


@pytest.mark.parametrize("output", [None, "", "not json", "[]"])
def test_no_claim_from_unreadable_output(
    skill_repo: EngineRepo, output: str | None
) -> None:
    runner = _runner(_turn(skill_repo, output=output))
    inputs = inputs_for(skill_repo, runner)
    result = run_pass(skill_repo, runner, inputs=inputs)
    assert (
        blocked_details(result, retry=False)
        == "engine_turn_failed: codex_review_unparseable"
    )
    assert inputs.session_round is not None
    assert not inputs.session_round.posts.ids


@pytest.mark.parametrize("mutate", [True, False])
def test_failure_precedence_and_claims(skill_repo: EngineRepo, mutate: bool) -> None:
    output = json.dumps(
        {
            "ticket_read_error": "ignored",
            "posted_comment_ids": ["IC_partial"],
            "post_failure_reason": "part two failed",
        }
    )
    runner = _runner(_turn(skill_repo, mutate=mutate, exit_code=1, output=output))
    inputs = inputs_for(skill_repo, runner)
    result = run_pass(skill_repo, runner, inputs=inputs)
    assert inputs.session_round is not None
    assert inputs.session_round.posts.ids == ["IC_partial"]
    assert inputs.session_round.posts.failures == ["part two failed"]
    if mutate:
        blocked_details(result, reason=READ_ONLY_ROLE_WROTE, retry=False)
    else:
        assert blocked_details(result, retry=False) == "engine_turn_failed: codex_error"


@pytest.mark.parametrize("mutate", [False, True])
def test_timeout_reads_completed_report_before_cleanup(
    skill_repo: EngineRepo, mutate: bool
) -> None:
    def timeout(argv: list[str], stdin: str | None) -> CodexRunResult:
        summary = StubEngine(skill_repo).run(ROUND_ID, mutate=mutate)
        report = engine_report(
            skill_repo,
            summary,
            posted_comment_ids=[" IC_first ", "", "IC_first"],
            post_failure_reason=" part two failed ",
        )
        Path(argv[argv.index("-o") + 1]).write_text(report)
        with patch("cw.codex_runner.subprocess.Popen") as spawn:
            spawn.return_value.communicate.side_effect = subprocess.TimeoutExpired(
                argv, 1
            )
            result = RealCodexRunner().run(skill_repo.worktree, argv, 1, stdin=stdin)
        assert result.timed_out
        assert result.output_file_content is None
        return result

    runner = _runner(timeout)
    inputs = inputs_for(skill_repo, runner)
    outcome = run_pass(skill_repo, runner, inputs=inputs)
    assert outcome.verdict is None
    if mutate:
        blocked_details(outcome, reason=READ_ONLY_ROLE_WROTE, retry=False)
    else:
        assert (
            blocked_details(outcome, retry=True) == "engine_turn_failed: codex_timeout"
        )
    assert not Path(_argv(runner)[-1]).exists()
    assert inputs.session_round is not None
    assert inputs.session_round.posts.ids == ["IC_first"]
    assert inputs.session_round.posts.failures == ["part two failed"]
    assert claimed_ids(inputs.task) == {"IC_first"}


class TestOneTurnFailures:
    def test_no_session_no_launch(self, skill_repo: EngineRepo) -> None:
        runner = _runner(_turn(skill_repo))
        inputs = dataclasses.replace(inputs_for(skill_repo, runner), session_round=None)
        result = run_pass(skill_repo, runner, inputs=inputs)
        blocked_details(result, reason="plan_missing_context", retry=False)
        assert runner.calls == []

    def test_exit_zero_with_no_summary_is_retryable_engine_no_summary(
        self, skill_repo: EngineRepo
    ) -> None:
        outcome = run_pass(skill_repo, _runner(_turn(skill_repo, skip=True)))

        details = blocked_details(outcome, retry=True)
        assert details == FRICTION[EngineRoundFailure.ENGINE_NO_SUMMARY].format(
            path=str(_summary_file(skill_repo).resolve())
        )

    def test_a_summary_seeded_before_the_pass_does_not_count(
        self, skill_repo: EngineRepo
    ) -> None:
        StubEngine(skill_repo).run(ROUND_ID)
        assert _summary_file(skill_repo).exists()

        outcome = run_pass(skill_repo, _runner(_turn(skill_repo, skip=True)))

        assert blocked_details(outcome, retry=True).startswith("engine_no_summary:")

    def test_an_invalid_summary_is_a_retryable_summary_invalid(
        self, skill_repo: EngineRepo
    ) -> None:
        bad = make_summary([_MUST_FIX], verdict="PASS")

        outcome = run_pass(skill_repo, _runner(_turn(skill_repo, bad)))

        assert blocked_details(outcome, retry=True).startswith(
            "engine_summary_invalid:"
        )

    def test_a_stale_head_sha_is_a_retryable_head_mismatch(
        self, skill_repo: EngineRepo
    ) -> None:
        stale = make_summary(head_sha="b" * 40)

        outcome = run_pass(skill_repo, _runner(_turn(skill_repo, stale)))

        assert blocked_details(outcome, retry=True).startswith("engine_head_mismatch:")

    @pytest.mark.parametrize(
        ("reply", "reason", "retry"),
        [
            (CodexRunResult(-1, "", "", timed_out=True), "codex_timeout", True),
            (CodexRunResult(1, _CAPACITY_STDOUT, ""), "codex_model_capacity", True),
            (
                CodexRunResult(1, _TOO_LARGE_STDOUT, ""),
                "codex_input_too_large",
                False,
            ),
            (CodexRunResult(1, "", "boom"), "codex_error", False),
        ],
        ids=["timeout", "capacity", "input-too-large", "plain-exit-1"],
    )
    def test_a_failed_turn_is_engine_turn_failed_with_the_mapped_reason(
        self,
        skill_repo: EngineRepo,
        reply: CodexRunResult,
        reason: str,
        retry: bool,
    ) -> None:
        outcome = run_pass(skill_repo, _runner(reply))

        message = _role_message_detail(reply)
        expected = f"engine_turn_failed: {reason}"
        # #4171: codex's own message follows the friction line.
        assert blocked_details(outcome, retry=retry) == (
            f"{expected} {message}" if message else expected
        )

    def test_a_usage_limit_parks_retryable(self, skill_repo: EngineRepo) -> None:
        """#4171: the one turn's usage limit parks ``codex_usage_limit``."""
        outcome = run_pass(skill_repo, _runner(usage_limit_result()))

        assert blocked_details(outcome, reason="codex_usage_limit", retry=True) == (
            f"engine-turn (codex_usage_limit) {USAGE_LIMIT_MESSAGE}"
        )

    def test_a_failed_turn_that_wrote_a_summary_is_still_engine_turn_failed(
        self, skill_repo: EngineRepo
    ) -> None:
        outcome = run_pass(skill_repo, _runner(_turn(skill_repo, exit_code=1)))

        assert (
            blocked_details(outcome, retry=False) == "engine_turn_failed: codex_error"
        )

    def test_a_turn_that_edits_the_tree_is_parked_and_restored(
        self, skill_repo: EngineRepo
    ) -> None:
        runner = _runner(_turn(skill_repo, exit_code=1, mutate=True))

        outcome = run_pass(skill_repo, runner)

        details = blocked_details(outcome, reason=READ_ONLY_ROLE_WROTE, retry=False)
        assert not Path(_argv(runner)[-1]).exists()
        assert "engine-turn" in details
        assert "src/a.py" in details
        assert git_in(skill_repo.worktree, "status", "--porcelain") == ""
        assert (skill_repo.worktree / "src" / "a.py").read_text() == "x = 1\n"


def test_scratch_requires_verified_git_metadata(tmp_path: Path) -> None:
    from cw.codex_review._engine_turn import _private_scratch

    assert _private_scratch(tmp_path) is None


class TestTurnStream:
    """#4603: a failed engine turn keeps its redacted event stream."""

    _STREAM = '{"type":"thread.started","thread_id":"t-engine"}\n'

    @staticmethod
    def _streams() -> list[str]:
        bundle = diagnostics_bundle_dir("s-engine")
        return sorted(path.name for path in bundle.glob("*-stream.jsonl"))

    def _streaming(
        self, repo: EngineRepo, *args: Any, **kwargs: Any
    ) -> Callable[[list[str], str | None], CodexRunResult]:
        reply = _turn(repo, *args, **kwargs)
        return lambda argv, stdin: dataclasses.replace(
            reply(argv, stdin), stdout=self._STREAM
        )

    @pytest.mark.parametrize(
        ("kwargs", "category"),
        [
            ({"exit_code": 1}, "nonzero_exit"),
            ({"output": None}, "missing_output"),
            ({"output": " "}, "empty_output"),
            ({"output": "{"}, "invalid_json"),
            ({"skip": True}, "schema_mismatch"),
            (
                {"summary": make_summary([_MUST_FIX], verdict="PASS")},
                "schema_mismatch",
            ),
            ({"mutate": True}, "runtime_error"),
        ],
        ids=[
            "nonzero",
            "missing",
            "empty",
            "json",
            "no-summary",
            "invalid-summary",
            "refused",
        ],
    )
    def test_a_failed_turn_keeps_its_stream(
        self, skill_repo: EngineRepo, kwargs: dict[str, Any], category: str
    ) -> None:
        outcome = run_pass(skill_repo, _runner(self._streaming(skill_repo, **kwargs)))

        assert outcome.result.status == "blocked"
        (name,) = self._streams()
        assert name.startswith(f"engine-turn-{category}-")

    def test_a_usage_limit_keeps_its_stream(self, skill_repo: EngineRepo) -> None:
        run_pass(skill_repo, _runner(usage_limit_result()))

        assert len(self._streams()) == 1

    def test_a_good_turn_keeps_none(self, skill_repo: EngineRepo) -> None:
        outcome = run_pass(skill_repo, _runner(self._streaming(skill_repo)))

        assert outcome.result.status == "stage_complete"
        assert self._streams() == []
