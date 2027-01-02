"""A codex lane running a repo review engine, through the background review (#3216).

Drives ``cw.codex_background._review_and_confirm`` (and the unit above it) over a
real tmp git repo carrying the stub engine, with a scripted codex runner. The
two Claude-boundary tests are the load-bearing ones: the engine round itself
makes no Claude call (R22), and a clean engine verdict under the default confirm
backend leads to the confirm round's Claude calls and nothing else.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.claude_review import ClaudeRunResult
from cw.claude_review._runner import FakeClaudeRunner, RealClaudeRunner
from cw.codex_background import _review_and_confirm, _run_codex_review_and_complete
from cw.codex_background_types import ReviewOutcome
from cw.codex_plan._turn_io import TurnLog
from cw.codex_runner import CodexRunResult
from cw.codex_usage import UsageAccumulator
from cw.config import get_client, load_state, save_state
from cw.dev_queue import load_dev_queue
from cw.dispatch.loop import consume_completed_sessions
from cw.events import read_events
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models import (
    ClientConfig,
    CwState,
    LaneConfig,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    Stage,
    TicketTask,
)
from cw.models.client import ReviewConfig
from cw.models.engine_round import EngineRoundInput, summary_sha256
from cw.models.usage import UsageStage
from cw.posted_comments import claimed_ids
from cw.read_only_guard import READ_ONLY_ROLE_WROTE
from cw.review_convergence import LEDGER_RELATIVE_PATH, load_ledger
from cw.review_engine.constants import (
    ENGINE_AGGREGATOR_PREAMBLE,
    ENGINE_PREAMBLE,
    ENGINE_ROLE,
    ENGINE_ROLE_PREAMBLE,
)
from cw.review_engine.materialize import engine_paths
from cw.review_engine.prior import round_input_path
from cw.review_engine.validate import (
    ValidatedSummary,
    engine_precheck,
    validate_engine_summary,
)
from cw.review_findings import REVIEW_VERDICT_JSON_RELATIVE_PATH
from cw.stage_preamble import CW_POSTS_RULE
from cw.ticket_snapshot import StdinDocument, append_pending, read_for_stage
from tests._claude_review_helpers import RoleAwareClaudeRunner, review_envelope
from tests._clients_yaml import write_clients_yaml
from tests._codex_review_helpers import (
    _FIX_NOOP,
    _doc_json,
    _finding_payload,
    _is_fix_argv,
    seed_codex_stage_run,
)
from tests._review_engine_helpers import (
    EngineRepo,
    StubEngine,
    copy_engine_fixture,
    engine_finding,
    invoke,
    make_engine_repo,
    make_summary,
)
from tests._shared.bindings_builders import LINEAR_RENAMED_TOOLS, bindings_linear_mcp
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.codex_limit_streams import usage_limit_result
from tests._shared.engine_round_helpers import ENGINE_ROUND_STUB, SKILL, engine_runner
from tests._shared.git_repos import git_in
from tests._shared.outbox_builders import entries_for
from tests._shared.session_round import SessionClaudeRunner, prompt_sha, session_doc
from tests._shared.session_seeding import _make_daemon_session
from tests._tool_fakes import (
    ScriptedCodexRunner,
    WritingReply,
    codex_usage_stdout,
    stdin_contains,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_BUDGET = 600


@pytest.fixture
def no_real_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real ``RealClaudeRunner`` can never launch ``claude`` in this module."""

    def _refuse(*_args: object, **_kwargs: object) -> ClaudeRunResult:
        msg = "RealClaudeRunner.run must not be reached"
        raise AssertionError(msg)

    monkeypatch.setattr(RealClaudeRunner, "run", _refuse)
    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")


def _client(repo: EngineRepo, *, confirm_backend: str | None = None) -> ClientConfig:
    review: dict[str, object] = {
        "convergence": "clean",
        "engine": {"skill": SKILL},
    }
    if confirm_backend is not None:
        review["confirm_backend"] = confirm_backend
    return ClientConfig(
        name=repo.client,
        workspace_path=repo.worktree,
        default_branch="main",
        review=ReviewConfig.model_validate(review),
    )


def _invalid_manifest_repo(
    make_git_repo: Callable[..., Path], tmp_path: Path
) -> EngineRepo:
    """A repo whose manifest is present but invalid (#4332): the lane refuses it."""
    engine = copy_engine_fixture(tmp_path, ENGINE_ROUND_STUB, manifest_version=2)
    return make_engine_repo(make_git_repo, engine_files=engine, name="invalid-repo")


def _task(repo: EngineRepo) -> TicketTask:
    return TicketTask(
        ticket_id=repo.ticket,
        client=repo.client,
        stage=Stage.REVIEW,
        scope_hint="small",
    )


def _review(
    repo: EngineRepo,
    client: ClientConfig,
    runner: ScriptedCodexRunner,
    *,
    budget: int | None = None,
) -> ReviewOutcome:
    return _review_and_confirm(
        runner=runner,
        task=_task(repo),
        worktree=repo.worktree,
        client=client,
        wall_clock_budget_seconds=budget,
        deadline=None,
        sid="bg-engine",
        config_model=None,
        config_reasoning_effort=None,
        posts=TurnLog(),
    )


class TestEngineRoundMakesNoClaudeCall:
    """R22: no Claude call from the preflight, the roles, the aggregator or record."""

    def test_confirm_backend_none_never_touches_claude(
        self,
        engine_repo: EngineRepo,
        monkeypatch: pytest.MonkeyPatch,
        no_real_claude: None,
    ) -> None:
        fake = FakeClaudeRunner()
        monkeypatch.setattr("cw.codex_background.RealClaudeRunner", lambda: fake)
        runner = engine_runner()

        outcome = _review(
            engine_repo, _client(engine_repo, confirm_backend="none"), runner
        )

        assert fake.calls == []
        stdins = [str(call["stdin"]) for call in runner.calls]
        assert len(stdins) == 3
        assert stdins[2].startswith(ENGINE_AGGREGATOR_PREAMBLE)
        assert ENGINE_ROLE_PREAMBLE in stdins[0]
        # The engine preambles already forbid posting, so the rule is not added.
        for stdin in stdins:
            assert "push or post anything" in stdin
            assert CW_POSTS_RULE not in stdin
        assert outcome.result.status == "stage_complete"
        assert outcome.result.blocker is None
        assert outcome.verdict is not None
        assert [r.reviewer_role for r in outcome.verdict.agents_run] == [ENGINE_ROLE]

    def test_the_default_confirm_backend_makes_only_the_confirm_rounds_calls(
        self,
        engine_repo: EngineRepo,
        monkeypatch: pytest.MonkeyPatch,
        no_real_claude: None,
    ) -> None:
        claude = RoleAwareClaudeRunner(
            lambda role: ClaudeRunResult(0, review_envelope(_doc_json(role=role)), "")
        )
        monkeypatch.setattr("cw.codex_background.RealClaudeRunner", lambda: claude)
        runner = engine_runner()

        outcome = _review(engine_repo, _client(engine_repo), runner)

        assert claude.roles, "the default backend runs a Claude confirm round"
        assert ENGINE_ROLE not in claude.roles
        for prompt in claude.prompts:
            assert ENGINE_ROLE_PREAMBLE not in prompt
            assert ENGINE_AGGREGATOR_PREAMBLE not in prompt
            assert "cw-engine.json" not in prompt
        assert len(runner.calls) == 3
        assert outcome.result.blocker is None


class TestWallClockBudget:
    """ADR-0014: the engine adds no budget of its own to the roles or aggregator."""

    def test_roles_and_aggregator_run_under_the_lanes_budget(
        self, engine_repo: EngineRepo, no_real_claude: None
    ) -> None:
        runner = engine_runner()

        with patch("cw.codex_background.RealClaudeRunner", FakeClaudeRunner):
            _review(
                engine_repo,
                _client(engine_repo, confirm_backend="none"),
                runner,
                budget=_BUDGET,
            )

        timeouts = [call["timeout"] for call in runner.calls]
        *role_timeouts, aggregator_timeout = timeouts
        assert aggregator_timeout == _BUDGET
        assert len(role_timeouts) == 2
        assert all(isinstance(t, int) and 0 < t <= _BUDGET for t in role_timeouts)


class TestStartupRefusal:
    def test_an_invalid_manifest_parks_before_the_resume_check_and_any_codex_call(
        self, make_git_repo: Callable[..., Path], tmp_path: Path, no_real_claude: None
    ) -> None:
        repo = _invalid_manifest_repo(make_git_repo, tmp_path)
        runner = engine_runner()

        with (
            patch("cw.codex_background.resume_pending_confirm") as resume,
            patch("cw.codex_background.run_review_with_fix_loop") as loop,
        ):
            outcome = _review(repo, _client(repo), runner)

        resume.assert_not_called()
        loop.assert_not_called()
        assert runner.calls == []
        assert outcome.verdict is None
        assert outcome.result.status == "blocked"
        assert outcome.result.blocker is not None
        assert outcome.result.blocker.reason == "review_engine_unsupported_backend"
        assert outcome.result.blocker.retry_eligible is False
        assert "cause=manifest_invalid" in outcome.result.blocker.details


class TestStagedSentinel:
    def test_the_persisted_sentinel_carries_the_stamped_stage_facts(
        self, engine_repo: EngineRepo, no_real_claude: None
    ) -> None:
        """The A1 path: ``stamp_stage_facts`` runs on the engine result too."""
        save_state(CwState(sessions=[_make_daemon_session(id="bg-engine")]))
        client = _client(engine_repo, confirm_backend="none")

        with (
            patch("cw.codex_background.RealClaudeRunner", FakeClaudeRunner),
            patch(
                "cw.codex_background.load_effective_config",
                return_value=OrchestratorConfig(),
            ),
            patch("cw.codex_background._post_daemon_verdict_comment") as post,
        ):
            _run_codex_review_and_complete(
                runner=engine_runner(),
                task=_task(engine_repo),
                worktree=engine_repo.worktree,
                client=client,
                wall_clock_budget_seconds=None,
                sid="bg-engine",
                sess_name=f"{client.name}/auto-dev/{engine_repo.ticket}",
                config_model=None,
                config_reasoning_effort=None,
            )

        persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
        assert persisted.status == "stage_complete"
        assert persisted.plan_source is not None
        assert persisted.fork_point_sha == git_in(
            engine_repo.worktree, "merge-base", "origin/main", "HEAD"
        )
        assert persisted.commits == []
        # Manifest roles still use daemon delivery.
        post.assert_called_once()

    def test_a_startup_refusal_is_persisted_as_the_sessions_result(
        self, make_git_repo: Callable[..., Path], tmp_path: Path, no_real_claude: None
    ) -> None:
        repo = _invalid_manifest_repo(make_git_repo, tmp_path)
        save_state(CwState(sessions=[_make_daemon_session(id="bg-refuse")]))
        client = _client(repo)
        runner = engine_runner()

        with (
            patch(
                "cw.codex_background.load_effective_config",
                return_value=OrchestratorConfig(),
            ),
            patch("cw.codex_background._post_daemon_verdict_comment") as post,
            patch("cw.codex_background.resume_pending_confirm") as resume,
        ):
            _run_codex_review_and_complete(
                runner=runner,
                task=_task(repo),
                worktree=repo.worktree,
                client=client,
                wall_clock_budget_seconds=None,
                sid="bg-refuse",
                sess_name=f"{client.name}/auto-dev/{repo.ticket}",
                config_model=None,
                config_reasoning_effort=None,
            )

        post.assert_not_called()
        resume.assert_not_called()
        assert runner.calls == []
        persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
        assert persisted.status == "blocked"
        assert persisted.blocker is not None
        assert persisted.blocker.reason == "review_engine_unsupported_backend"
        assert persisted.blocker.retry_eligible is False


def _snapshots(prompt: str) -> tuple[list[str], list[str]]:
    """Use both commands as rendered. Only the newly delivered id is a placeholder."""
    initial, after = re.findall(r"cw (ticket snapshot [^`\n]+)", prompt)
    return shlex.split(initial), shlex.split(after)


def _submit(args: list[str], claimed: list[str], *, published: bool = False) -> None:
    """Only the unclaimed control may bind, before and after dispatch."""
    assert claimed_ids(load_dev_queue().tasks[0]) == (
        set(claimed) if published else set()
    )
    body = (
        RESOLUTIONS_MARKER
        + "\n## Pre-flight Resolutions (operator)\n\n1. Do not touch the "
        + "`widget_registry` table."
    )
    document = StdinDocument.model_validate(
        {
            "title": "Review",
            "body": "Body",
            "comments": [
                {
                    "id": comment_id,
                    "author": "operator",
                    "author_id": "operator",
                    "created_at": "2026-04-12T01:00:00Z",
                    "body": body
                    if comment_id != "control"
                    else body.replace("widget_registry", "control_table"),
                }
                for comment_id in ["control", *claimed]
            ],
        }
    )
    result = invoke(*args, "--from-json", "-", input_text=document.model_dump_json())
    assert result.exit_code == 0, result.output
    record = json.loads(result.stdout)
    assert record["row_found"]
    assert record["trust"]["comments"] == [
        {"id": "control", "binding": True, "reason": "bound"},
        *({"id": value, "binding": False, "reason": "claimed"} for value in claimed),
    ]


def _emit(repo: EngineRepo, summary: dict[str, object], index: int) -> None:
    directory = repo.worktree.parent / f"parts-{index}"
    directory.mkdir()
    body = directory / "body"
    body.write_text(
        "Engine result before ledger and confirmation\n" + json.dumps(summary)
    )
    result = invoke(
        "post-comment",
        repo.ticket,
        "-c",
        repo.client,
        "--body-file",
        str(body),
        "--emit-only",
        "--out-dir",
        str(directory),
    )
    assert result.exit_code == 0, result.output
    parts = json.loads(result.stdout)["out_files"]
    assert parts
    for path in parts:
        text = Path(path).read_text()
        assert text.rstrip().endswith("\n\n<!-- cw-agent-authored -->")
        assert str(summary["head_sha"]) in text
        assert str(summary["verdict"]) in text


class _Skill:
    def __init__(self, repo: EngineRepo, case: str) -> None:
        self.repo = repo
        self.case = case
        self.heads: list[str] = []
        self.digests: list[str] = []
        self.ids: list[str] = []
        self.runner = (
            ScriptedCodexRunner()
            .add(stdin_contains(ENGINE_PREAMBLE), self.turn)
            .add(
                lambda argv, _stdin: _is_fix_argv(argv),
                WritingReply({"src/a.py": "x = 2\n"}, _FIX_NOOP),
            )
        )

    def turn(self, argv: list[str], stdin: str | None) -> CodexRunResult:
        assert stdin
        assert all(tool in stdin for tool in LINEAR_RENAMED_TOOLS.values())
        assert "--emit-only" in stdin
        assert "--posted-id" in stdin
        line = next(
            s for s in stdin.splitlines() if s.startswith("cw review engine preview")
        )
        args = shlex.split(line)[1:]
        head = prompt_sha(stdin)
        assert head == git_in(self.repo.worktree, "rev-parse", "HEAD")
        repo = dataclasses.replace(self.repo, head=head)
        rid = args[args.index("--round-id") + 1]
        setup = json.loads(
            round_input_path(engine_paths(repo.worktree, rid).round_dir).read_bytes()
        )
        assert setup["basis"]["mode"] == ("delta" if self.heads else "full")
        if self.heads:
            assert setup["basis"]["prior_head"] == self.heads[-1]
            assert setup["acceptance_ids"] == ["ac"]
            assert "--posted-id=post-1" in stdin
        self.heads.append(head)
        output = self.answer(repo, rid, args, stdin)
        if self.case == "guard":
            (repo.worktree / "src/a.py").write_text("x = 3\n")
        if self.case == "limit":
            return dataclasses.replace(usage_limit_result(), output_file_content=output)
        timeout = self.case == "timeout"
        if timeout:
            assert output
            Path(argv[argv.index("-o") + 1]).write_text(output)
            output = None  # RealCodexRunner skips the file on TimeoutExpired.
        return CodexRunResult(
            -1 if timeout else 0,
            codex_usage_stdout(input_tokens=50, output_tokens=5),
            "",
            timed_out=timeout,
            output_file_content=output,
        )

    def answer(
        self, repo: EngineRepo, rid: str, args: list[str], prompt: str
    ) -> str | None:
        case = self.case
        index = len(self.heads)
        if case == "read":
            StubEngine(repo).run(rid)
            return json.dumps(
                {
                    "reviewed_sha": repo.head,
                    "ticket_read_error": "linear_get_issue failed",
                    "summary_sha256": None,
                }
            )
        initial, after = _snapshots(prompt)
        if case == "timeout":
            context = json.loads(
                (repo.worktree / ".claude/cw-context.json").read_bytes()
            )
            append_pending(
                repo.worktree,
                client=repo.client,
                ticket_id=repo.ticket,
                session_id=context["session_id"],
                document=StdinDocument(title="Review", body="Pending submission"),
            )
        else:
            _submit(initial, self.ids)
        blocking = index == 1 and case in ("fix", "blocking", "change-finding")
        findings = [engine_finding("MUST_FIX")] if blocking else []
        criteria = [{"id": "ac", "status": "PASS", "evidence": None}]
        path = StubEngine(repo).run(rid, make_summary(findings, acceptance=criteria))
        result = invoke(*args)
        assert result.exit_code == 0, result.output
        preview = json.loads(result.stdout)
        self.digests.append(preview["summary_sha256"])
        summary = preview["summary"]
        assert summary["head_sha"] == repo.head
        assert summary["verdict"] == ("FAIL" if blocking else "PASS")
        _emit(repo, summary, index)
        ids = [] if case in ("failed", "silent") else [f"post-{index}"]
        if ids:
            self.ids.extend(ids)
            if case != "timeout":
                after[after.index("<id>")] = ids[0]
                _submit(after, self.ids)
        if case in ("change-verdict", "change-finding"):
            StubEngine(repo).run(
                rid,
                make_summary(
                    [engine_finding("MUST_FIX", summary="Changed finding")],
                    acceptance=criteria,
                ),
            )
            # The replacement passes the same independent checks at this head.
            assert engine_precheck(repo.worktree, repo.head) is None
            other = validate_engine_summary(
                path,
                expect_head=repo.head,
                skill=SKILL,
                setup=EngineRoundInput.model_validate_json(
                    round_input_path(path.parent).read_bytes()
                ),
            )
            assert isinstance(other, ValidatedSummary)
            assert summary_sha256(other.summary) != self.digests[-1]
        elif case == "reformat":
            path.write_text(json.dumps(json.loads(path.read_bytes()), indent=4))
        elif case == "invalid":
            path.write_text("{}")
        elif case == "missing":
            return None
        elif case == "malformed":
            return "{"
        return json.dumps(
            {
                "reviewed_sha": repo.head if case != "wrong" else "b" * 40,
                "ticket_read_error": None,
                "summary_sha256": "invalid"
                if case == "git-recovered"
                else self.digests[-1],
                "posted_comment_ids": ids,
                "post_failure_reason": "delivery failed"
                if case in ("failed", "partial", "git-recovered", "timeout")
                else None,
            }
        )


@pytest.fixture
def skill_repo(
    make_git_repo: Callable[..., Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_config_dir: Path,
    no_real_claude: None,
) -> EngineRepo:
    repo = make_engine_repo(make_git_repo)
    monkeypatch.chdir(repo.worktree)
    return repo


def _background(
    skill: _Skill, *, per_role: bool | None = None, confirm: bool = False
) -> AutoDevResult:
    repo = skill.repo
    sid = json.loads((repo.worktree / ".claude/cw-context.json").read_bytes())[
        "session_id"
    ]
    seed_codex_stage_run(
        worktree=repo.worktree,
        client_name=repo.client,
        ticket_id=repo.ticket,
        session_id=sid,
        task_updates={"scope_hint": "small"},
    )
    root = repo.worktree.parent / "workspace"
    root.mkdir()
    _write_tracker_config(root, "linear")
    client = _client(repo, confirm_backend=None if confirm else "none").model_copy(
        update={
            "workspace_path": root,
            "bindings": bindings_linear_mcp(
                tools=LINEAR_RENAMED_TOOLS,
                operator_ids=("operator",),
                harnesses=("codex", "claude-native"),
            ),
            "lanes": [
                LaneConfig(
                    name="default",
                    codex_review_per_role=per_role,
                    codex_fix_loop_enabled=skill.case
                    in ("fix", "change-verdict", "change-finding"),
                )
            ],
        }
    )
    write_clients_yaml(client)
    (task,) = [row for row in load_dev_queue().tasks if row.stage == Stage.REVIEW]
    assert (task.client, task.ticket_id, task.session_id) == (
        repo.client,
        repo.ticket,
        sid,
    )
    assert task.snapshot_digest is None
    if skill.case == "read":
        _submit(["ticket", "snapshot", repo.ticket, "-c", repo.client, "--json"], [])
    session = next(s for s in load_state().sessions if s.id == sid)
    usage = UsageAccumulator(sid, repo.ticket, {})
    _run_codex_review_and_complete(
        runner=usage.recording_runner(UsageStage.REVIEW_ROLE, skill.runner),
        task=task,
        worktree=repo.worktree,
        client=client,
        wall_clock_budget_seconds=None,
        sid=sid,
        sess_name=session.name,
        config_model=None,
        config_reasoning_effort=None,
        usage=usage,
    )
    persisted = next(s for s in load_state().sessions if s.id == sid)
    result = AutoDevResult.model_validate(persisted.last_result)
    assert claimed_ids(task) == set(result.posted_comment_ids).intersection(skill.ids)
    events = [e.type for e in read_events()]
    assert events.count(OrchestratorEventType.SESSION_COMPLETED) == 1
    assert OrchestratorEventType.TICKET_SNAPSHOT_RECORDED in events
    assert OrchestratorEventType.REVIEW_VERDICT_COMMENT_SKIPPED not in events
    assert not any(e.value.startswith("outbox.") for e in events)
    assert not entries_for(repo.client, ticket=repo.ticket)
    snapshot = usage.snapshot()
    if skill.case == "limit":
        assert snapshot is None
    else:
        assert snapshot is not None
        assert set(snapshot.usage.by_stage) == {UsageStage.ENGINE_TURN}
    assert len(skill.runner.calls) == (3 if skill.case == "fix" else 1)
    return result


@pytest.mark.parametrize("per_role", [True, False, None])
@pytest.mark.parametrize("case", ["clean", "fix"])
def test_session_delivery(
    skill_repo: EngineRepo, case: str, per_role: bool | None
) -> None:
    skill = _Skill(skill_repo, case)
    result = _background(skill, per_role=per_role)
    assert result.status == "stage_complete", result.blocker
    assert result.posted_comment_ids == (
        ["post-1", "post-2"] if case == "fix" else ["post-1"]
    )
    assert (skill_repo.worktree / REVIEW_VERDICT_JSON_RELATIVE_PATH).is_file()
    if case == "fix":
        assert "widget_registry" in str(skill.runner.calls[1]["stdin"])
        assert result.review.fix_cycles_used == 1


@pytest.mark.parametrize(
    "case", ["clean", "partial", "failed", "silent", "reformat", "blocking"]
)
def test_delivery_does_not_change_engine_decision(
    skill_repo: EngineRepo, case: str
) -> None:
    skill = _Skill(skill_repo, case)
    result = _background(skill)
    assert result.posted_comment_ids == (
        [] if case in ("failed", "silent") else ["post-1"]
    )
    if case == "silent":
        assert (
            result.post_failure_reason
            == "the REVIEW turn reported neither a comment id nor a post failure"
        )
    elif case in ("failed", "partial"):
        assert result.post_failure_reason == "delivery failed"
    assert result.status == ("blocked" if case == "blocking" else "stage_complete")
    ledger = load_ledger(skill_repo.worktree / LEDGER_RELATIVE_PATH)
    if case == "blocking":
        assert ledger is None
        assert result.blocker is not None
        assert result.blocker.reason == "codex_must_fix_findings"
        return
    assert ledger is not None
    checkpoint = ledger.rounds[0].engine_review
    assert checkpoint is not None
    assert checkpoint.acceptance_ids == ["ac"]
    assert checkpoint.basis.mode == "full"
    assert checkpoint.skill == SKILL
    assert not checkpoint.findings
    assert ledger.rounds[0].reviewed_sha == skill_repo.head


@pytest.mark.parametrize(
    "case",
    [
        "read",
        "missing",
        "malformed",
        "wrong",
        "invalid",
        "change-verdict",
        "change-finding",
    ],
)
def test_untrusted_round_never_reaches_confirmation(
    skill_repo: EngineRepo, case: str
) -> None:
    skill = _Skill(skill_repo, case)
    with (
        patch("cw.codex_review._engine_round._synthesize") as synthesize,
        patch("cw.codex_fix_loop._driver._run_fix_and_commit") as fix,
    ):
        result = _background(skill, confirm=True)
    synthesize.assert_not_called()
    fix.assert_not_called()
    assert result.blocker is not None
    assert result.posted_comment_ids == (
        [] if case in ("read", "missing", "malformed") else ["post-1"]
    )
    if case == "read":
        assert result.blocker.reason == "plan_missing_context"
        assert not result.blocker.retry_eligible
        assert "linear_get_issue" in result.blocker.details
    elif case == "invalid":
        assert result.blocker.details.startswith("engine_summary_invalid:")
    else:
        assert result.blocker.details == "engine_turn_failed: codex_review_unparseable"
    ledger = load_ledger(skill_repo.worktree / LEDGER_RELATIVE_PATH)
    assert ledger is None or not ledger.rounds


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("guard", READ_ONLY_ROLE_WROTE),
        ("timeout", "agent_block"),
        ("limit", "codex_usage_limit"),
    ],
)
def test_failed_turn_preserves_delivery(
    skill_repo: EngineRepo, case: str, reason: str
) -> None:
    with patch("cw.codex_usage.arm_codex_usage_limit"):
        result = _background(_Skill(skill_repo, case), confirm=True)
    assert result.blocker is not None
    assert result.blocker.reason == reason
    assert result.posted_comment_ids == ["post-1"]
    if case == "timeout":
        assert "codex_timeout" in result.blocker.details
        assert result.post_failure_reason == "delivery failed"
        snapshot = read_for_stage(_task(skill_repo), "review")
        assert snapshot is not None
        assert snapshot.body == "Pending submission"


def _assert_dispatched_claim(repo: EngineRepo) -> None:
    """The next session reads a fresh ticket without any --posted-id flags."""
    (before,) = load_dev_queue().tasks
    assert before.status == QueueItemStatus.RUNNING
    assert not claimed_ids(before)
    assert consume_completed_sessions() == 1
    (after,) = load_dev_queue().tasks
    assert after.stage == Stage.REVIEW
    assert after.status == QueueItemStatus.BLOCKED_ON_USER
    (claim,) = after.posted_comments
    assert claim.session_id == before.session_id
    assert claim.stage == Stage.REVIEW
    _submit(
        ["ticket", "snapshot", repo.ticket, "-c", repo.client, "--json"],
        ["post-1"],
        published=True,
    )
    assert not entries_for(repo.client, ticket=repo.ticket)


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("partial", OSError()),
        ("partial", subprocess.CalledProcessError(1, "git")),
        ("git-recovered", subprocess.CalledProcessError(1, "git")),
    ],
)
def test_git_error_after_delivery(
    skill_repo: EngineRepo, case: str, error: Exception
) -> None:
    with (
        patch(
            "cw.codex_review._engine_round.engine_precheck", side_effect=error
        ) as git,
        patch("cw.codex_review._engine_round._synthesize") as synthesize,
    ):
        result = _background(_Skill(skill_repo, case), confirm=True)
    git.assert_called_once_with(skill_repo.worktree, skill_repo.head)
    synthesize.assert_not_called()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert not result.blocker.retry_eligible
    assert "engine_turn_failed: check_unverifiable" in result.blocker.details
    assert "Git" in result.blocker.details
    assert type(error).__name__ in result.blocker.details
    assert result.posted_comment_ids == ["post-1"]
    assert result.post_failure_reason == "delivery failed"
    assert not (skill_repo.worktree / REVIEW_VERDICT_JSON_RELATIVE_PATH).exists()
    (session,) = load_state().sessions
    streams = diagnostics_bundle_dir(session.id).glob("engine-turn-*-stream.jsonl")
    (stream,) = streams
    assert stream.name.startswith("engine-turn-runtime_error-")
    assert load_ledger(skill_repo.worktree / LEDGER_RELATIVE_PATH) is None
    _assert_dispatched_claim(skill_repo)


def test_git_error_during_synthesis_keeps_claim(skill_repo: EngineRepo) -> None:
    with patch(
        "cw.codex_review._verdict._synthesis.git_output",
        side_effect=subprocess.CalledProcessError(1, "git"),
    ) as git:
        result = _background(_Skill(skill_repo, "partial"), confirm=True)
    git.assert_called_once()
    assert result.status == "blocked"
    assert result.blocker is not None
    assert result.blocker.reason == "agent_block"
    assert "CalledProcessError" in result.blocker.details
    assert result.posted_comment_ids == ["post-1"]
    assert result.post_failure_reason == "delivery failed"
    _assert_dispatched_claim(skill_repo)


@pytest.mark.parametrize(
    ("case", "ids"),
    [
        ("clean", ["post-1"]),
        ("fix", ["post-1", "post-2"]),
        ("partial", ["post-1"]),
        ("failed", []),
    ],
)
def test_session_confirmation(
    skill_repo: EngineRepo, case: str, ids: list[str]
) -> None:
    def read_ticket(_worktree: Path) -> None:
        # The result hasn't been published. Only the live read's command can
        # tell the snapshot helper that the unmarked resolution is ours.
        initial, after = _snapshots(confirm.stdins[0])
        _submit(initial, ids)
        after[after.index("<id>")] = "IC_confirm"
        _submit(after, [*ids, "IC_confirm"])

    confirm = SessionClaudeRunner(posted=("IC_confirm",), side_effect=read_ticket)
    with patch("cw.codex_background.RealClaudeRunner", lambda: confirm):
        result = _background(_Skill(skill_repo, case), confirm=True)
    assert len(confirm.stdins) == 1
    ticket = confirm.stdins[0].split("## Reviewers", 1)[0]
    assert all(f"--posted-id={value}" in ticket for value in ids)
    assert result.posted_comment_ids == [*ids, "IC_confirm"]


def test_resumed_engine_confirmation_keeps_its_park_and_session(
    skill_repo: EngineRepo,
) -> None:
    down = SessionClaudeRunner(raw_result=ClaudeRunResult(1, "", "overloaded"))
    with patch("cw.codex_background.RealClaudeRunner", lambda: down):
        first = _background(_Skill(skill_repo, "clean"), confirm=True)
    assert first.blocker is not None
    assert first.blocker.reason == "confirm_backend_unavailable"
    runner = ScriptedCodexRunner()
    role = "Code Quality Reviewer"
    finding = _finding_payload(
        file="src/a.py", line_start=1, line_end=1, evidence="x = 1"
    )
    confirm = SessionClaudeRunner({role: session_doc(role, finding)})
    posts = TurnLog()
    with patch("cw.codex_background.RealClaudeRunner", lambda: confirm):
        outcome = _review_and_confirm(
            runner=runner,
            task=load_dev_queue().tasks[0],
            worktree=skill_repo.worktree,
            client=get_client(skill_repo.client),
            wall_clock_budget_seconds=None,
            deadline=None,
            sid="resume",
            config_model=None,
            config_reasoning_effort=None,
            posts=posts,
        )
    assert not runner.calls
    assert len(confirm.stdins) == 1
    # A new run relies on persisted claims, never the previous run's context.
    assert "--posted-id=post-1" not in confirm.stdins[0]
    assert not outcome.cw_posts
    assert posts.ids == ["IC_1"]
    assert outcome.result.blocker is not None
    assert outcome.result.blocker.reason == "review_confirm_must_fix"
