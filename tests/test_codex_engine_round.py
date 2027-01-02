"""One repo review engine pass on a codex review lane (#3216, RFC 0018 A4).

Drives ``cw.codex_review._engine_round.run_engine_pass`` over a real tmp git
repo whose default branch carries the stub engine
(``tests/fixtures/review_engine_stub``: a manifest, two role specs and an
aggregation prompt), a scripted codex runner and a fixed ``round_id``. Every
failure is a blocked result; none records an event.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from cw.auto_dev_result import REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON
from cw.codex_review import (
    CODEX_MUST_FIX_FINDINGS,
    _prepare_review_pass,
    synthesize_codex_review_result,
)
from cw.codex_review._context import EngineRoster
from cw.codex_review._engine_round import (
    _role_failure,
    engine_unresolvable_blocked,
)
from cw.codex_review._shard import ReviewInputTooLargeError, plan_prompt_shards
from cw.codex_review._shard_run import ShardedRun
from cw.codex_runner import CodexRunResult
from cw.events import read_events
from cw.exceptions import CwError
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.models.engine_round import EngineRoundInput
from cw.read_only_guard import READ_ONLY_ROLE_WROTE
from cw.review_engine.constants import (
    ENGINE_AGGREGATOR_PREAMBLE,
    ENGINE_PREAMBLE,
    ENGINE_ROLE,
    ENGINE_ROLE_PREAMBLE,
    FRICTION,
    EngineRoundFailure,
    engine_refusal_details,
)
from cw.review_engine.context import EngineContext
from cw.review_engine.materialize import (
    MaterializedSkill,
    MaterializeError,
    engine_paths,
    materialize_skill,
)
from cw.review_engine.prior import round_input_path
from cw.review_engine.validate import SummaryFailure
from cw.review_finding_dispositions import FindingDisposition, _disposition_key
from cw.review_findings import ShardRecord
from tests._codex_review_helpers import (
    _doc_json,
    _ok_result,
    _shard_limit_inputs,
    _stem_content,
)
from tests._review_convergence_helpers import codex_audit_fixture
from tests._review_engine_helpers import (
    EngineRepo,
    StubEngine,
    engine_finding,
    make_engine_repo,
    manifest_directory_engine,
)
from tests._shared.codex_limit_streams import USAGE_LIMIT_MESSAGE, usage_limit_result
from tests._shared.engine_round_helpers import (
    ENGINE_ROUND_LOGGER,
    ENGINE_ROUND_STUB,
    QUALITY_MARK,
    ROUND_ID,
    SECURITY_MARK,
    SKILL,
    _aggregation,
    aggregator_stdins,
    blocked_details,
    engine_report,
    engine_runner,
    inputs_for,
    run_pass,
    seed_delta_round,
    spec_for,
    task_for,
)
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._tool_fakes import ScriptedCodexRunner, stdin_contains

if TYPE_CHECKING:
    from collections.abc import Callable


_SECURITY_SPEC = (ENGINE_ROUND_STUB / "agents" / "security.md").read_text(
    encoding="utf-8"
)
_QUALITY_SPEC = (ENGINE_ROUND_STUB / "agents" / "quality.md").read_text(
    encoding="utf-8"
)
_SKILL_DIR = f".claude/skills/{SKILL}"
_MUST_FIX = engine_finding(
    "MUST_FIX",
    rule_id="security.injection",
    summary="Unsafe command construction.",
    evidence="x = 1",
)


def _stdins(runner: ScriptedCodexRunner) -> list[str]:
    return [str(call["stdin"]) for call in runner.calls]


def _role_stdins(runner: ScriptedCodexRunner) -> list[str]:
    return [s for s in _stdins(runner) if not s.startswith(ENGINE_AGGREGATOR_PREAMBLE)]


def _failure_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == ENGINE_ROUND_LOGGER and r.levelno == logging.WARNING
    ]


class TestPass:
    def test_two_roles_then_the_aggregator_give_a_clean_engine_document(
        self, engine_repo: EngineRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: dict[str, Any] = {}

        def _spy(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return synthesize_codex_review_result(**kwargs)

        monkeypatch.setattr(
            "cw.codex_review._engine_round.synthesize_codex_review_result", _spy
        )
        runner = engine_runner()

        outcome = run_pass(engine_repo, runner)

        assert outcome.result.status == "stage_complete"
        assert outcome.result.blocker is None
        assert outcome.verdict is not None
        assert outcome.verdict.blocking is False
        assert [r.reviewer_role for r in outcome.verdict.agents_run] == [ENGINE_ROLE]
        assert outcome.prepared is not None
        assert outcome.prepared.roles == ["security", "quality"]
        (document,) = captured["documents"]
        assert document.reviewer_role == ENGINE_ROLE
        assert captured["failures"] == []
        stdins = _stdins(runner)
        assert len(stdins) == 3
        assert stdins[2].startswith(ENGINE_AGGREGATOR_PREAMBLE)
        assert SECURITY_MARK in stdins[0]
        assert QUALITY_MARK in stdins[1]
        summary = (
            engine_repo.worktree / ".cw" / "review-engine" / ROUND_ID / "summary.json"
        )
        assert (
            json.loads(summary.read_text(encoding="utf-8"))["head_sha"]
            == engine_repo.head
        )

    def test_each_role_spec_follows_the_role_preamble_under_its_heading(
        self, engine_repo: EngineRepo
    ) -> None:
        runner = engine_runner()

        run_pass(engine_repo, runner)

        security, quality, aggregator = _stdins(runner)
        assert (
            f"## Agent Specification\n{ENGINE_ROLE_PREAMBLE}\n\n{_SECURITY_SPEC}"
            in security
        )
        assert (
            f"## Agent Specification\n{ENGINE_ROLE_PREAMBLE}\n\n{_QUALITY_SPEC}"
            in quality
        )
        assert aggregator.startswith(ENGINE_AGGREGATOR_PREAMBLE)
        assert "## Aggregation Instructions" in aggregator
        assert f"Reviewed head: {engine_repo.head}" in aggregator

    def test_a_blocking_finding_blocks_with_a_verdict(
        self, engine_repo: EngineRepo
    ) -> None:
        runner = engine_runner(aggregation=_aggregation([_MUST_FIX]))

        outcome = run_pass(engine_repo, runner)

        assert outcome.result.status == "blocked"
        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == CODEX_MUST_FIX_FINDINGS
        assert outcome.verdict is not None
        assert outcome.verdict.blocking is True
        assert [f.rule_id for f in outcome.verdict.must_fix] == ["security.injection"]
        assert outcome.verdict.must_fix[0].source == "engine"

    def test_second_engine_pass_uses_a_delta_for_roles_and_aggregation(
        self, engine_repo: EngineRepo
    ) -> None:
        criteria = [{"id": "ac-1", "status": "PASS", "evidence": None}]
        runner = engine_runner(
            aggregation=_aggregation([_MUST_FIX], acceptance=criteria)
        )
        first = run_pass(engine_repo, runner)
        assert first.verdict is not None
        finding = first.verdict.must_fix[0]
        moved = seed_delta_round(engine_repo, first)

        runner = engine_runner(aggregation=_aggregation(acceptance=criteria))
        second = run_pass(moved, runner, cycle=1, round_id="next")
        assert second.verdict is not None
        checkpoint = second.verdict.engine_review
        assert checkpoint is not None
        assert checkpoint.basis.mode == "delta"
        assert checkpoint.basis.prior_head == engine_repo.head
        assert second.prepared is not None
        assert second.prepared.delta_changed_files == frozenset({"src/b.py"})

        path = round_input_path(engine_paths(moved.worktree, "next").round_dir)
        prepared = EngineRoundInput.model_validate_json(path.read_bytes())
        assert prepared.acceptance_ids == ["ac-1"]
        assert prepared.prior_findings[0].finding.fingerprint == finding.fingerprint
        assert prepared.prior_findings[0].disposition == "fixed"
        assert all(str(path) in prompt for prompt in _stdins(runner))
        assert len(_stdins(runner)) == 3

    def test_a_default_round_id_is_generated(
        self, engine_repo: EngineRepo, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=ENGINE_ROUND_LOGGER):
            run_pass(engine_repo, engine_runner(), cycle=2, round_id=None)

        (info,) = [
            r.getMessage() for r in caplog.records if r.name == ENGINE_ROUND_LOGGER
        ]
        assert "round_id=codex-2-" in info


class TestObservability:
    def test_one_info_per_pass_and_no_event(
        self,
        engine_repo: EngineRepo,
        caplog: pytest.LogCaptureFixture,
        record_event_spy: MagicMock,
    ) -> None:
        with caplog.at_level(logging.INFO, logger=ENGINE_ROUND_LOGGER):
            run_pass(
                engine_repo,
                engine_runner(aggregation=_aggregation([_MUST_FIX])),
                cycle=3,
            )

        infos = [
            r.getMessage()
            for r in caplog.records
            if r.name == ENGINE_ROUND_LOGGER and r.levelno == logging.INFO
        ]
        assert infos == [
            f"codex engine round: ticket={engine_repo.ticket} cycle=3 roles=2 "
            f"round_id={ROUND_ID}"
        ]
        assert _failure_warnings(caplog) == []
        record_event_spy.assert_not_called()
        assert read_events() == []

    def test_one_warning_per_failure_and_no_event(
        self,
        engine_repo: EngineRepo,
        caplog: pytest.LogCaptureFixture,
        record_event_spy: MagicMock,
    ) -> None:
        runner = engine_runner(security=CodexRunResult(1, "", "boom"))

        with caplog.at_level(logging.INFO, logger=ENGINE_ROUND_LOGGER):
            run_pass(engine_repo, runner, cycle=1)

        assert _failure_warnings(caplog) == [
            f"codex engine round failed: ticket={engine_repo.ticket} cycle=1 "
            "failure=engine_role_failed"
        ]
        record_event_spy.assert_not_called()
        assert read_events() == []

    def test_a_park_warns_once(
        self, engine_repo: EngineRepo, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _commit_in_a_role(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            commit_tracked_file(engine_repo.worktree, "src/moved.py", "y = 2\n")
            return _ok_result("security")

        with caplog.at_level(logging.INFO, logger=ENGINE_ROUND_LOGGER):
            run_pass(engine_repo, engine_runner(security=_commit_in_a_role))

        assert _failure_warnings(caplog) == [
            f"codex engine round failed: ticket={engine_repo.ticket} cycle=0 "
            f"failure={READ_ONLY_ROLE_WROTE}"
        ]


class TestRoleFailures:
    @pytest.mark.parametrize(
        ("reply", "reason", "retry"),
        [
            (CodexRunResult(-1, "", "", timed_out=True), "codex_timeout", True),
            (CodexRunResult(1, "", "boom"), "codex_error", False),
            (
                CodexRunResult(0, "", "", output_file_content="{not json"),
                "codex_review_unparseable",
                False,
            ),
            (
                CodexRunResult(
                    0,
                    "",
                    "",
                    output_file_content=_doc_json(role="security", status="failed"),
                ),
                "failed_document",
                False,
            ),
        ],
        ids=["timeout", "nonzero", "invalid-json", "failed-document"],
    )
    def test_a_failed_role_skips_the_aggregator_and_blocks_retryably(
        self, engine_repo: EngineRepo, reply: CodexRunResult, reason: str, retry: bool
    ) -> None:
        runner = engine_runner(security=reply)

        outcome = run_pass(engine_repo, runner)

        details = blocked_details(outcome, retry=retry)
        assert details == FRICTION[EngineRoundFailure.ENGINE_ROLE_FAILED].format(
            role="security", reason=reason
        )
        assert aggregator_stdins(runner) == []
        assert outcome.prepared is not None

    def test_an_exhausted_budget_fails_the_first_role(
        self, engine_repo: EngineRepo
    ) -> None:
        runner = engine_runner()
        inputs = inputs_for(engine_repo, runner, wall_clock_budget_seconds=1)

        outcome = run_pass(engine_repo, runner, inputs=inputs)

        assert blocked_details(outcome, retry=True) == FRICTION[
            EngineRoundFailure.ENGINE_ROLE_FAILED
        ].format(role="security", reason="budget_exhausted")
        assert _stdins(runner) == []

    def test_a_second_role_failure_is_reported_when_the_first_succeeds(
        self, engine_repo: EngineRepo
    ) -> None:
        runner = engine_runner(quality=CodexRunResult(-1, "", "", timed_out=True))

        outcome = run_pass(engine_repo, runner)

        assert "quality (codex_timeout)" in blocked_details(outcome, retry=True)

    def test_an_unreviewed_shard_is_a_role_failure_of_its_own(self) -> None:
        unreviewed = ShardRecord(
            index=2,
            files=["a.py"],
            prompt_chars=10,
            roles_reviewed=["security"],
            reviewed=False,
        )
        run = ShardedRun([], [], {}, [], [unreviewed])

        assert _role_failure(run) == ("*", "unreviewed_shard")
        assert _role_failure(ShardedRun([], [], {}, [], [])) is None


class TestShardedRoles:
    def _sharded_repo(self, repo: EngineRepo) -> tuple[int, int]:
        """Three more files; returns ``(limit that shards them, shard count)``."""
        for relpath in ("pkg_a/a1.py", "pkg_b/b1.py", "pkg_c/c1.py"):
            commit_tracked_file(repo.worktree, relpath, _stem_content(relpath, 60))
        roster = EngineRoster(
            (
                ("security", f"{ENGINE_ROLE_PREAMBLE}\n\n{_SECURITY_SPEC}"),
                ("quality", f"{ENGINE_ROLE_PREAMBLE}\n\n{_QUALITY_SPEC}"),
            )
        )
        prepared = _prepare_review_pass(
            task_for(repo),
            repo.worktree,
            "main",
            config_branch="main",
            engine_roster=roster,
        )
        overhead, costs = _shard_limit_inputs(prepared)
        limit = overhead + 2 * max(costs.values())
        shards = len(plan_prompt_shards(prepared, limit))
        assert shards > 1
        return limit, shards

    def test_every_role_reviews_every_shard_then_the_aggregator_runs(
        self, engine_repo: EngineRepo
    ) -> None:
        limit, shards = self._sharded_repo(engine_repo)
        runner = engine_runner()

        outcome = run_pass(
            engine_repo,
            runner,
            inputs=inputs_for(engine_repo, runner, max_prompt_chars=limit),
        )

        assert outcome.result.status == "stage_complete"
        assert len(_role_stdins(runner)) == 2 * shards
        assert len(aggregator_stdins(runner)) == 1

    def test_a_role_failing_on_a_shard_fails_the_round(
        self, engine_repo: EngineRepo
    ) -> None:
        limit, _shards = self._sharded_repo(engine_repo)
        runner = engine_runner(security=CodexRunResult(1, "", "boom"))

        outcome = run_pass(
            engine_repo,
            runner,
            inputs=inputs_for(engine_repo, runner, max_prompt_chars=limit),
        )

        assert "security (codex_error)" in blocked_details(outcome, retry=False)
        assert aggregator_stdins(runner) == []


class TestUsageLimit:
    """#4171: a usage limit parks ``codex_usage_limit``, retryable, not agent_block."""

    def test_a_role_usage_limit_parks_retryable(self, engine_repo: EngineRepo) -> None:
        runner = engine_runner(security=usage_limit_result())

        outcome = run_pass(engine_repo, runner)

        details = blocked_details(outcome, reason="codex_usage_limit", retry=True)
        assert details.endswith(f"(codex_usage_limit) {USAGE_LIMIT_MESSAGE}")
        assert aggregator_stdins(runner) == []

    def test_an_aggregator_usage_limit_parks_retryable(
        self, engine_repo: EngineRepo
    ) -> None:
        runner = engine_runner(aggregation=usage_limit_result())

        outcome = run_pass(engine_repo, runner)

        assert blocked_details(outcome, reason="codex_usage_limit", retry=True) == (
            f"engine-aggregator (codex_usage_limit) {USAGE_LIMIT_MESSAGE}"
        )

    def test_a_generic_role_failure_carries_the_codex_message(
        self, engine_repo: EngineRepo
    ) -> None:
        stdout = codex_audit_fixture("failed_turn.jsonl")
        runner = engine_runner(security=CodexRunResult(1, stdout, ""))

        outcome = run_pass(engine_repo, runner)

        details = blocked_details(outcome, retry=False)
        assert details.startswith("engine_role_failed: ")
        assert details.endswith("(codex_error) <redacted upstream error>")


class TestAggregatorFailures:
    @pytest.mark.parametrize(
        ("reply", "prefix", "retry"),
        [
            (
                CodexRunResult(-1, "", "", timed_out=True),
                "engine_aggregation_failed: codex_timeout",
                True,
            ),
            (
                CodexRunResult(2, "", "boom"),
                "engine_aggregation_failed: codex_error",
                False,
            ),
            (
                CodexRunResult(0, "", "", output_file_content=""),
                "engine_aggregation_failed: empty_output",
                False,
            ),
            (
                CodexRunResult(0, "", "", output_file_content=None),
                "engine_aggregation_failed: missing_output",
                False,
            ),
            (
                CodexRunResult(0, "", "", output_file_content="{nope"),
                "engine_aggregation_failed: invalid_json",
                False,
            ),
            (
                _aggregation(counts={}),
                "engine_aggregation_failed: schema_mismatch",
                False,
            ),
            (
                _aggregation(coverage="PARTIAL"),
                "engine_coverage_incomplete: coverage=PARTIAL",
                True,
            ),
            (
                _aggregation(coverage="FAILED"),
                "engine_coverage_incomplete: coverage=FAILED",
                True,
            ),
            (
                _aggregation([engine_finding("NIT")], verdict="FAIL"),
                "engine_summary_invalid: fail_without_gating_finding",
                True,
            ),
        ],
        ids=[
            "timeout",
            "nonzero",
            "empty",
            "missing",
            "invalid-json",
            "schema-invalid",
            "partial",
            "failed",
            "fail-without-gating",
        ],
    )
    def test_each_failure_blocks_retryably_with_its_friction(
        self, engine_repo: EngineRepo, reply: CodexRunResult, prefix: str, retry: bool
    ) -> None:
        runner = engine_runner(aggregation=reply)

        outcome = run_pass(engine_repo, runner)

        assert blocked_details(outcome, retry=retry).startswith(prefix)
        assert len(aggregator_stdins(runner)) == 1
        assert outcome.prepared is not None

    @pytest.mark.parametrize(
        ("failure_reason", "retry"),
        [("codex_timeout", True), (None, False)],
        ids=["structured-transient", "no-structured-reason"],
    )
    def test_retry_eligibility_reads_the_structured_reason_not_the_text(
        self,
        engine_repo: EngineRepo,
        monkeypatch: pytest.MonkeyPatch,
        failure_reason: str | None,
        retry: bool,
    ) -> None:
        """#3446: a detail ending in a transient reason no longer decides retry."""
        failure = SummaryFailure(
            EngineRoundFailure.ENGINE_AGGREGATION_FAILED,
            "x: y: codex_timeout" if failure_reason is None else "x: y: z",
            failure_reason=failure_reason,
        )
        monkeypatch.setattr(
            "cw.codex_review._engine_round.run_codex_aggregator",
            lambda **_kwargs: failure,
        )

        outcome = run_pass(engine_repo, engine_runner())

        assert blocked_details(outcome, retry=retry) == failure.detail

    def test_an_input_too_large_rejection_is_known_and_not_retryable(
        self, engine_repo: EngineRepo
    ) -> None:
        """#3441: the emitted string is unchanged and stays non-transient."""
        stdout = (
            Path(__file__).parent
            / "fixtures"
            / "codex_audit_events"
            / "input_too_large_turn_failed.jsonl"
        ).read_text(encoding="utf-8")
        runner = engine_runner(aggregation=CodexRunResult(1, stdout, ""))

        outcome = run_pass(engine_repo, runner)

        # #4171: codex's message follows the unchanged friction line.
        assert blocked_details(outcome, retry=False) == (
            "engine_aggregation_failed: codex_input_too_large "
            "input_too_large: actual_chars 1379349 > max_chars 1048576"
        )

    def test_a_role_that_commits_is_refused_and_head_restored(
        self, engine_repo: EngineRepo
    ) -> None:
        """#4249: a role's own commit is refused by its guard, not a head mismatch."""

        def _commit_in_a_role(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            commit_tracked_file(engine_repo.worktree, "src/moved.py", "y = 2\n")
            return _ok_result("security")

        runner = engine_runner(security=_commit_in_a_role)

        outcome = run_pass(engine_repo, runner)

        details = blocked_details(outcome, reason=READ_ONLY_ROLE_WROTE, retry=False)
        assert "security" in details
        assert git_in(engine_repo.worktree, "rev-parse", "HEAD") == engine_repo.head
        assert not (engine_repo.worktree / "src" / "moved.py").exists()

    def test_a_role_that_dirties_the_tree_is_refused_and_restored(
        self, engine_repo: EngineRepo
    ) -> None:
        """#4249: the role's guard restores the edit and parks the round."""

        def _edit_in_a_role(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            (engine_repo.worktree / "src" / "a.py").write_text(
                "x = 99\n", encoding="utf-8"
            )
            return _ok_result("quality")

        runner = engine_runner(quality=_edit_in_a_role)

        outcome = run_pass(engine_repo, runner)

        details = blocked_details(outcome, reason=READ_ONLY_ROLE_WROTE, retry=False)
        assert "src/a.py" in details
        assert git_in(engine_repo.worktree, "status", "--porcelain") == ""

    def test_an_aggregator_that_writes_is_refused(
        self, engine_repo: EngineRepo
    ) -> None:
        """#4249: the aggregation turn runs under the ``engine-aggregator`` guard."""

        def _edit_in_aggregation(
            _argv: list[str], _stdin: str | None
        ) -> CodexRunResult:
            (engine_repo.worktree / "src" / "a.py").write_text(
                "x = 7\n", encoding="utf-8"
            )
            return _aggregation()

        runner = engine_runner(aggregation=_edit_in_aggregation)

        outcome = run_pass(engine_repo, runner)

        details = blocked_details(outcome, reason=READ_ONLY_ROLE_WROTE, retry=False)
        assert "engine-aggregator" in details
        assert git_in(engine_repo.worktree, "status", "--porcelain") == ""

    def test_a_summary_write_failure_is_engine_no_summary_and_not_retryable(
        self, engine_repo: EngineRepo
    ) -> None:
        """A directory where the summary file goes: cw cannot write it.

        cw writes the summary on the codex lane, so this is an environment
        failure outside the transient retry policy: a plain requeue would hit
        the same unwritable path.
        """
        summary_dir = (
            engine_repo.worktree / ".cw" / "review-engine" / ROUND_ID / "summary.json"
        )

        def _block_summary(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            summary_dir.mkdir(parents=True, exist_ok=True)
            return _aggregation()

        runner = engine_runner(aggregation=_block_summary)

        outcome = run_pass(engine_repo, runner)

        assert blocked_details(outcome, retry=False).startswith("engine_no_summary:")

    def test_an_unwritable_aggregation_scratch_is_engine_no_summary(
        self, engine_repo: EngineRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#3436: the scratch OSError reaches the pass as a typed block."""

        def _unwritable(_session_id: str) -> Path:
            msg = "read-only state dir"
            raise OSError(msg)

        monkeypatch.setattr(
            "cw.codex_review._engine_aggregate._codex_scratch_dir", _unwritable
        )
        runner = engine_runner()

        outcome = run_pass(engine_repo, runner)

        assert blocked_details(outcome, retry=False).startswith("engine_no_summary:")
        assert aggregator_stdins(runner) == []


class TestDiffBaseAndMaterialize:
    def test_a_branch_editing_the_skill_still_runs_the_default_branch_engine(
        self, engine_repo: EngineRepo
    ) -> None:
        """The branch's copy of the engine never runs; the default branch's does."""
        commit_tracked_file(
            engine_repo.worktree, f"{_SKILL_DIR}/SKILL.md", "weakened skill\n"
        )
        commit_tracked_file(
            engine_repo.worktree, f"{_SKILL_DIR}/cw-engine.json", "not json\n"
        )
        runner = engine_runner()

        outcome = run_pass(engine_repo, runner)

        assert outcome.result.status == "stage_complete"
        assert len(_role_stdins(runner)) == 2
        assert len(aggregator_stdins(runner)) == 1
        skill_dir = engine_paths(engine_repo.worktree, ROUND_ID).skill_dir
        copied = sorted(p for p in skill_dir.rglob("*") if p.is_file())
        assert copied
        for path in copied:
            rel = path.relative_to(skill_dir).as_posix()
            default = git_in(engine_repo.worktree, "show", f"main:{_SKILL_DIR}/{rel}")
            assert path.read_text(encoding="utf-8").rstrip("\n") == default

    def test_an_unresolvable_diff_base_is_a_retryable_block_before_codex(
        self, engine_repo: EngineRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _unresolvable(_worktree: Path, _base: str) -> str:
            msg = "merge-base failed"
            raise CwError(msg)

        monkeypatch.setattr(
            "cw.codex_review._engine_round.resolve_loop_diff_base", _unresolvable
        )
        runner = engine_runner()

        outcome = run_pass(engine_repo, runner)

        assert blocked_details(outcome, retry=True) == FRICTION[
            EngineRoundFailure.ENGINE_UNRESOLVABLE
        ].format(skill=SKILL, cause="default_branch_unresolved")
        assert runner.calls == []
        assert outcome.prepared is None

    def test_an_unresolvable_default_branch_is_retryable_agent_block(
        self, engine_repo: EngineRepo, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = engine_runner()
        spec = spec_for(engine_repo, default_branch="nonexistent")
        with caplog.at_level(logging.INFO, logger=ENGINE_ROUND_LOGGER):
            outcome = run_pass(engine_repo, runner, spec=spec)
        assert spec.mode == "roles"
        assert "codex engine mode changed" not in caplog.text

        assert blocked_details(outcome, retry=True) == FRICTION[
            EngineRoundFailure.ENGINE_UNRESOLVABLE
        ].format(skill=SKILL, cause="default_branch_unresolved")
        assert runner.calls == []

    def test_the_unresolvable_block_is_the_shared_lane_start_builder(
        self, engine_repo: EngineRepo
    ) -> None:
        """#3438: round time and lane start build the same block."""
        outcome = run_pass(
            engine_repo,
            engine_runner(),
            spec=spec_for(engine_repo, default_branch="nonexistent"),
        )

        shared = engine_unresolvable_blocked(
            ticket_id=engine_repo.ticket,
            worktree=engine_repo.worktree,
            skill=SKILL,
            cause="default_branch_unresolved",
        )
        assert shared.blocker is not None
        details = blocked_details(outcome, reason=shared.blocker.reason, retry=True)
        assert details == shared.blocker.details

    def test_a_skill_that_is_not_on_the_default_branch_is_unresolvable(
        self, engine_repo: EngineRepo
    ) -> None:
        outcome = run_pass(
            engine_repo,
            engine_runner(),
            spec=spec_for(engine_repo, skill="no-such-skill"),
        )

        assert blocked_details(outcome, retry=True) == FRICTION[
            EngineRoundFailure.ENGINE_UNRESOLVABLE
        ].format(skill="no-such-skill", cause="skill_not_found")

    def test_a_dirty_tree_before_the_materialize_is_unresolvable(
        self, engine_repo: EngineRepo
    ) -> None:
        (engine_repo.worktree / "src" / "a.py").write_text("x = 5\n", encoding="utf-8")
        runner = engine_runner()

        outcome = run_pass(engine_repo, runner)

        assert blocked_details(outcome, retry=True) == FRICTION[
            EngineRoundFailure.ENGINE_UNRESOLVABLE
        ].format(skill=SKILL, cause="materialize_failed")
        assert runner.calls == []

    def test_a_materialize_error_carries_its_cause(
        self, engine_repo: EngineRepo, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _fail(*_args: object, **_kwargs: object) -> None:
            cause = "skill_unreadable"
            raise MaterializeError(cause, "x")

        monkeypatch.setattr("cw.codex_review._engine_round.materialize_skill", _fail)

        outcome = run_pass(engine_repo, engine_runner())

        assert blocked_details(outcome, retry=True) == FRICTION[
            EngineRoundFailure.ENGINE_UNRESOLVABLE
        ].format(skill=SKILL, cause="skill_unreadable")


class TestManifestAtRoundTime:
    def _repo_with_manifest(
        self, make_git_repo: Callable[..., Path], tmp_path: Path, manifest: str
    ) -> EngineRepo:
        engine = tmp_path / "engine-files"
        for source in ENGINE_ROUND_STUB.rglob("*"):
            if source.is_file():
                target = engine / source.relative_to(ENGINE_ROUND_STUB)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(source.read_bytes())
        (engine / "cw-engine.json").write_text(manifest, encoding="utf-8")
        return make_engine_repo(
            make_git_repo, engine_files=engine, name="manifest-repo"
        )

    @pytest.mark.parametrize(
        ("manifest", "cause"),
        [
            ("{}", "manifest_invalid"),
            (
                json.dumps(
                    {
                        "manifest_version": 1,
                        "backends": ["claude-native"],
                        "roles": [{"id": "a", "agent_spec": "agents/security.md"}],
                        "aggregation_prompt": "prompts/aggregate.md",
                    }
                ),
                "codex_not_declared",
            ),
        ],
        ids=["invalid", "codex-not-declared"],
    )
    def test_a_manifest_that_fails_to_load_parks_unsupported_backend(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        manifest: str,
        cause: str,
    ) -> None:
        repo = self._repo_with_manifest(make_git_repo, tmp_path, manifest)
        runner = engine_runner()

        outcome = run_pass(repo, runner)

        details = blocked_details(
            outcome,
            reason=REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON,
            retry=False,
        )
        assert f"cause={cause}" in details
        assert "review engine refused on codex lane" in details
        assert runner.calls == []
        assert outcome.prepared is None

    def test_a_manifest_directory_is_invalid_not_absent(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        engine = manifest_directory_engine(tmp_path, ENGINE_ROUND_STUB)
        repo = make_engine_repo(
            make_git_repo, engine_files=engine, name="manifest-directory-repo"
        )

        outcome = run_pass(repo, engine_runner())

        details = blocked_details(
            outcome,
            reason=REVIEW_ENGINE_UNSUPPORTED_BACKEND_BLOCKER_REASON,
            retry=False,
        )
        assert "cause=manifest_invalid" in details
        assert details == engine_refusal_details(
            "codex", "manifest_invalid", "unreadable: -"
        )

    def test_a_manifest_deleted_after_the_start_check_runs_one_turn(
        self,
        engine_repo: EngineRepo,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#4332: a round-time absent manifest runs the one-turn round."""
        real = materialize_skill

        def _drop_manifest(
            worktree: Path,
            *,
            round_id: str,
            expect_head: str,
            context: EngineContext,
            diff_base: str,
            backend: str,
        ) -> MaterializedSkill:
            materialized = real(
                worktree,
                round_id=round_id,
                expect_head=expect_head,
                context=context,
                diff_base=diff_base,
                backend=backend,
            )
            (Path(materialized.skill_dir) / "cw-engine.json").unlink()
            return materialized

        monkeypatch.setattr(
            "cw.codex_review._engine_round.materialize_skill", _drop_manifest
        )

        def _skill_writes_the_summary(
            _argv: list[str], _stdin: str | None
        ) -> CodexRunResult:
            path = StubEngine(engine_repo).run(ROUND_ID)
            return CodexRunResult(
                0, "", "", output_file_content=engine_report(engine_repo, path)
            )

        runner = ScriptedCodexRunner().add(
            stdin_contains(ENGINE_PREAMBLE), _skill_writes_the_summary
        )

        self._transition(engine_repo, runner, caplog, "roles", "skill")
        assert len(runner.calls) == 1

    def test_manifest_appears(
        self, engine_repo: EngineRepo, caplog: pytest.LogCaptureFixture
    ) -> None:
        runner = engine_runner()
        self._transition(engine_repo, runner, caplog, "skill", "roles")
        assert len(runner.calls) == 3

    @staticmethod
    def _transition(
        repo: EngineRepo,
        runner: ScriptedCodexRunner,
        caplog: pytest.LogCaptureFixture,
        previous: str,
        current: str,
    ) -> None:
        from cw.codex_background_session import active_session, loop_snapshot_context
        from cw.ticket_snapshot import SnapshotContext

        spec = spec_for(repo)
        if previous == "skill":
            spec.mode = "skill"
        inputs = inputs_for(repo, runner)
        session = inputs.session_round
        assert session is not None
        refresh = MagicMock(return_value=None)
        context = loop_snapshot_context(SnapshotContext(resolve=refresh), session, spec)
        with caplog.at_level(logging.INFO, logger=ENGINE_ROUND_LOGGER):
            outcome = run_pass(
                repo,
                runner,
                cycle=2,
                spec=spec,
                inputs=dataclasses.replace(inputs, snapshots=context),
            )
        assert outcome.result.status == "stage_complete"
        assert spec.mode == current
        assert (active_session(session, spec) is session) == (current == "skill")
        assert session.posts.ids == (["IC_engine"] if current == "skill" else [])
        assert refresh.call_count == int(current == "roles")
        assert [
            r.getMessage()
            for r in caplog.records
            if r.name == ENGINE_ROUND_LOGGER
            and r.levelno == logging.INFO
            and "mode changed" in r.getMessage()
        ] == [
            f"codex engine mode changed ticket={repo.ticket} cycle=2 "
            f"previous={previous} current={current}"
        ]


class TestFullDiffReview:
    def test_a_re_review_reviews_the_whole_diff_not_the_delta(
        self, engine_repo: EngineRepo
    ) -> None:
        runner = engine_runner()
        first = run_pass(engine_repo, runner, cycle=0, round_id="round-0")
        assert first.prepared is not None
        commit_tracked_file(engine_repo.worktree, "src/b.py", "y = 2\n")

        second = run_pass(engine_repo, runner, cycle=1, round_id="round-1")

        prepared = second.prepared
        assert prepared is not None
        assert prepared.delta_diff is None
        assert prepared.delta_changed_files is None
        assert set(prepared.changed_files) == {"src/a.py", "src/b.py"}
        for role_stdin in _role_stdins(runner)[2:]:
            assert "src/a.py" in role_stdin
            assert "src/b.py" in role_stdin
            assert "x = 1" in role_stdin
            assert "y = 2" in role_stdin


class TestNeverRejected:
    def test_operator_settlements_leave_an_engine_finding_standing(
        self,
        engine_repo: EngineRepo,
        monkeypatch: pytest.MonkeyPatch,
        record_event_spy: MagicMock,
    ) -> None:
        """R20: the disposition ledger does not reach the verdict."""
        key = _disposition_key("src/a.py", "Unsafe command construction.")
        assert key is not None
        ledger = {
            key: FindingDisposition.model_validate(
                {
                    "outcome": "REJECTED",
                    "rationale": "settled by the operator",
                    "recorded_at": "2026-08-16T00:00:00Z",
                    "actor": "an-operator",
                    "reviewed_sha": engine_repo.head[:7],
                    "summary": "Unsafe command construction.",
                }
            )
        }
        captured: dict[str, Any] = {}

        def _spy(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return synthesize_codex_review_result(**kwargs)

        monkeypatch.setattr(
            "cw.codex_review._engine_round.synthesize_codex_review_result", _spy
        )
        runner = engine_runner(aggregation=_aggregation([_MUST_FIX]))

        outcome = run_pass(
            engine_repo,
            runner,
            inputs=inputs_for(
                engine_repo,
                runner,
                task=task_for(engine_repo, finding_dispositions=ledger),
            ),
        )

        assert outcome.prepared is not None
        assert key in outcome.prepared.finding_dispositions
        assert captured["finding_dispositions"] == {}
        assert outcome.verdict is not None
        assert outcome.verdict.blocking is True
        assert [f.rule_id for f in outcome.verdict.must_fix] == ["security.injection"]
        assert outcome.verdict.rejected == []
        record_event_spy.assert_not_called()
        assert read_events() == []


class TestPromptTooLarge:
    def test_the_pass_lets_the_planner_error_propagate_before_any_role_runs(
        self, engine_repo: EngineRepo
    ) -> None:
        runner = engine_runner()

        with pytest.raises(ReviewInputTooLargeError) as raised:
            run_pass(
                engine_repo,
                runner,
                inputs=inputs_for(engine_repo, runner, max_prompt_chars=10),
            )

        assert raised.value.max_chars == 10
        assert _stdins(runner) == []


class TestRoleStream:
    """#4603: a failed engine role turn keeps its redacted event stream."""

    @staticmethod
    def _streams() -> list[Path]:
        return sorted(diagnostics_bundle_dir("s-engine").glob("*-stream.jsonl"))

    @pytest.mark.parametrize(
        ("reply", "category"),
        [
            (
                CodexRunResult(-1, "", "", timed_out=True, partial_stdout="kept\n"),
                "timeout",
            ),
            (CodexRunResult(1, "kept\n", "boom"), "nonzero_exit"),
            (
                CodexRunResult(0, "kept\n", "", output_file_content="{not json"),
                "invalid_json",
            ),
        ],
        ids=["timeout", "nonzero", "invalid-json"],
    )
    def test_a_failed_role_keeps_its_stream(
        self, engine_repo: EngineRepo, reply: CodexRunResult, category: str
    ) -> None:
        run_pass(engine_repo, engine_runner(security=reply))

        (stream,) = self._streams()
        assert stream.name.startswith(f"security-{category}-")
        assert stream.read_text(encoding="utf-8") == "kept"

    def test_a_secret_line_reaches_neither_bundle_file(
        self, engine_repo: EngineRepo
    ) -> None:
        reply = CodexRunResult(1, "api_key = hunter2\nkept\n", "boom")

        run_pass(engine_repo, engine_runner(security=reply))

        (stream,) = self._streams()
        bundle = stream.with_name(stream.name.replace("-stream.jsonl", ".json"))
        for path in (stream, bundle):
            text = path.read_text(encoding="utf-8")
            assert "kept" in text
            assert "hunter2" not in text

    def test_a_refused_role_keeps_its_stream(self, engine_repo: EngineRepo) -> None:
        def _edits(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            (engine_repo.worktree / "src" / "a.py").write_text("x = 2\n")
            return dataclasses.replace(_ok_result("security"), stdout="kept\n")

        run_pass(engine_repo, engine_runner(security=_edits))

        (stream,) = self._streams()
        assert stream.name.startswith("security-runtime_error-")

    def test_good_roles_keep_none(self, engine_repo: EngineRepo) -> None:
        reply = dataclasses.replace(_ok_result("security"), stdout="{}\n")

        outcome = run_pass(engine_repo, engine_runner(security=reply))

        assert outcome.result.status == "stage_complete"
        assert self._streams() == []


class TestAggregatorStream:
    """#4603: a failed aggregation turn keeps its redacted event stream."""

    @staticmethod
    def _streams() -> list[str]:
        bundle = diagnostics_bundle_dir("s-engine")
        return sorted(path.name for path in bundle.glob("*-stream.jsonl"))

    @pytest.mark.parametrize(
        ("reply", "category"),
        [
            (CodexRunResult(2, "{}\n", "boom"), "nonzero_exit"),
            (CodexRunResult(0, "{}\n", ""), "missing_output"),
            (
                CodexRunResult(0, "{}\n", "", output_file_content="{nope"),
                "schema_mismatch",
            ),
            (
                dataclasses.replace(_aggregation(coverage="PARTIAL"), stdout="{}\n"),
                "schema_mismatch",
            ),
        ],
        ids=["nonzero", "missing", "invalid", "partial"],
    )
    def test_a_failed_aggregation_keeps_its_stream(
        self, engine_repo: EngineRepo, reply: CodexRunResult, category: str
    ) -> None:
        outcome = run_pass(engine_repo, engine_runner(aggregation=reply))

        assert outcome.result.status == "blocked"
        (name,) = self._streams()
        assert name.startswith(f"engine-aggregator-{category}-")

    def test_a_refused_aggregation_keeps_its_stream(
        self, engine_repo: EngineRepo
    ) -> None:
        def _edits(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            (engine_repo.worktree / "src" / "a.py").write_text("x = 2\n")
            return dataclasses.replace(_aggregation(), stdout="{}\n")

        run_pass(engine_repo, engine_runner(aggregation=_edits))

        (name,) = self._streams()
        assert name.startswith("engine-aggregator-runtime_error-")

    def test_a_good_aggregation_keeps_none(self, engine_repo: EngineRepo) -> None:
        reply = dataclasses.replace(_aggregation(), stdout="{}\n")

        outcome = run_pass(engine_repo, engine_runner(aggregation=reply))

        assert outcome.result.status == "stage_complete"
        assert self._streams() == []
