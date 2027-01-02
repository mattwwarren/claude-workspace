"""One codex review session per round (#4603): the turn, its prompt and its outcomes.

Drives ``cw.codex_review._session_round.run_session_round`` over a real tmp git
repo and a scripted codex runner. Routing through the fix loop and the background
thread is ``test_codex_session_round_flow.py``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import pytest

from cw.bindings_block import BINDINGS_BEGIN, bindings_block_for
from cw.claude_review import run_claude_session
from cw.codex_plan._turn_io import TurnLog
from cw.codex_post_commands import post_commands
from cw.codex_review import (
    CODEX_BUDGET_EXHAUSTED,
    SessionRound,
    _prepare_review_pass,
    run_review,
    synthesize_codex_review_result,
)
from cw.codex_review._session_prompt import FINDINGS_PATH, ROLE_PROMPT_DIR
from cw.codex_review._session_round import (
    SNAPSHOT_NOT_REFRESHED,
    run_session_round,
    session_round_schema,
)
from cw.codex_review._shard import plan_prompt_shards
from cw.codex_runner import CodexRunResult
from cw.contract_manifest import TICKET_SNAPSHOT_STEP
from cw.executor_diagnostics import diagnostics_bundle_dir
from cw.models import ClientConfig, Stage
from cw.models.bindings import Harness, TicketsBinding
from cw.read_only_guard import READ_ONLY_ROLE_WROTE, TurnOwner
from cw.review_engine.constants import role_slug
from cw.stage_preamble import CODEX_SESSION_POSTS_RULE
from cw.ticket_snapshot import StdinDocument, append_pending
from tests._codex_review_helpers import (
    _finding_payload,
    _large_diff_repo,
    _shard_limit_inputs,
    _task,
    exclude_cw_dir,
)
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.codex_limit_streams import usage_limit_result
from tests._shared.git_repos import git_in
from tests._shared.review_builders import _make_constraint
from tests._shared.session_round import (
    POSTING,
    SKILL,
    Delivery,
    SessionClaudeRunner,
    answer_session_turn,
    assert_transport,
    capture,
    is_session_turn,
    prompt_roles,
    prompt_sha,
    put_skill,
    replace_during_read,
    session_doc,
    turn_output,
)
from tests._tool_fakes import ScriptedCodexRunner, codex_usage_stdout

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_review._context import _ReviewPassInputs
    from cw.codex_review._shard_run import ShardedRun
    from cw.models import TicketTask
    from cw.review_findings import ReviewVerdict
    from tests._tool_fakes import CodexReply

_SID = "s-round"
_ROUND = "cw.codex_review._session_round"
_CODE = "Code Quality Reviewer"
_TESTS = "SysAdmin Reviewer"
_STREAM = codex_usage_stdout(input_tokens=5, output_tokens=2)


class _Ran(NamedTuple):
    run: ShardedRun
    runner: ScriptedCodexRunner
    posts: TurnLog
    prepared: _ReviewPassInputs
    spec: SessionRound

    @property
    def stdins(self) -> list[str]:
        return [str(call["stdin"]) for call in self.runner.calls]

    @property
    def reasons(self) -> dict[str, str]:
        return {f.role: f.reason for f in self.run.failures}


@pytest.fixture
def repo(make_worktree_with_change: Callable[..., Path]) -> Path:
    path = make_worktree_with_change(
        "wt-round", filename="new.py", content="def broken():\n"
    )
    exclude_cw_dir(path)
    return path


@pytest.fixture
def shard_repo(make_git_repo: Callable[[str], Path]) -> Path:
    path = _large_diff_repo(make_git_repo, "wt-round-shards")
    exclude_cw_dir(path)
    return path


def _workspace(tmp_path: Path, tracker: str) -> ClientConfig:
    """A client on *tracker*, configured outside the worktree under review."""
    root = tmp_path / f"ws-{tracker}"
    root.mkdir()
    _write_tracker_config(root, tracker)
    return ClientConfig(name="test", workspace_path=root, default_branch="main")


def _prepare(repo: Path, task: TicketTask | None = None) -> _ReviewPassInputs:
    return _prepare_review_pass(
        task or _task(), repo, "main", config_branch="main", session_round=True
    )


def _limit(prepared: _ReviewPassInputs) -> int:
    """A prompt limit that gives *prepared* exactly two or more shards."""
    overhead, costs = _shard_limit_inputs(prepared)
    limit = overhead + 2 * max(costs.values())
    assert len(plan_prompt_shards(prepared, limit)) > 1
    return limit


def _run(
    repo: Path,
    *replies: CodexReply,
    client: ClientConfig | None = None,
    budget: int | None = None,
    limit: int | None = None,
    prepared: _ReviewPassInputs | None = None,
    task: TicketTask | None = None,
) -> _Ran:
    """One round; the last of *replies* answers every further session turn."""
    runner = ScriptedCodexRunner()
    for reply in replies[:-1]:
        runner.add(is_session_turn, reply, times=1)
    if replies:
        runner.add(is_session_turn, replies[-1])
    posts = TurnLog()
    client = client or ClientConfig(
        name="test", workspace_path=repo, default_branch="main"
    )
    task = task or _task()
    prepared = prepared or _prepare(repo, task)
    spec = SessionRound(client=client, task=task, posts=posts)
    run = run_session_round(
        prepared,
        session_round=spec,
        runner=runner,
        worktree=repo,
        model=None,
        reasoning_effort=None,
        wall_clock_budget_seconds=budget,
        session_id=_SID,
        max_prompt_chars=limit,
        owner=TurnOwner.for_task(task),
    )
    return _Ran(run, runner, posts, prepared, spec)


def _synthesize(repo: Path, ran: _Ran) -> tuple[AutoDevResult, ReviewVerdict | None]:
    return synthesize_codex_review_result(
        task=_task(),
        worktree=repo,
        documents=ran.run.documents,
        failures=ran.run.failures,
        diff=ran.prepared.diff,
        reviewed_sha=ran.prepared.reviewed_sha,
        session_id=_SID,
        default_branch="main",
        fix_loop_enabled=False,
        pre_validation_rejected=ran.run.pre_validation_rejected,
    )


def _blocker(repo: Path, ran: _Ran) -> tuple[str, str]:
    result, _verdict = _synthesize(repo, ran)
    assert result.blocker is not None
    return result.blocker.reason, result.blocker.details


def _must_fix(file: str = "new.py", **overrides: Any) -> dict[str, object]:
    return _finding_payload(file=file, line_start=1, line_end=1, **overrides)


def _invalid_must_fix() -> dict[str, object]:
    return {**_must_fix(), "confidence": "BOGUS"}


def _streams() -> list[Path]:
    return sorted(diagnostics_bundle_dir(_SID).glob("*-stream.jsonl"))


def _objects(schema: object) -> list[dict[str, Any]]:
    """Every object schema nested anywhere in *schema*."""
    if isinstance(schema, list):
        return [found for item in schema for found in _objects(item)]
    if not isinstance(schema, dict):
        return []
    own = [schema] if schema.get("type") == "object" else []
    return own + [found for item in schema.values() for found in _objects(item)]


def _deliver(
    repo: Path, client: ClientConfig, *, claude_label: str = "Claude"
) -> tuple[_Ran, Delivery, Delivery]:
    captured: list[Delivery] = []

    def reply(argv: list[str], stdin: str | None) -> CodexRunResult:
        assert stdin
        captured.append(capture(repo, argv, stdin))
        return answer_session_turn()(argv, stdin)

    task = _task()
    constraint = "Keep the existing client defaults."
    task.operator_constraints.append(_make_constraint(constraint))
    prepared = _prepare_review_pass(
        task,
        repo,
        "main",
        config_branch="main",
        backend="claude",
        session_round=True,
    )
    ran = _run(repo, reply, client=client, task=task)
    assert all(constraint in text for text in prepared.prompts_by_role.values())
    assert prepared.roles == ran.prepared.roles
    assert prepared.prompts_by_role == ran.prepared.prompts_by_role
    assert (
        prepared.reviewed_sha
        == ran.prepared.reviewed_sha
        == git_in(repo, "rev-parse", "HEAD")
    )
    runner = SessionClaudeRunner()
    outcome = run_claude_session(
        prepared,
        session_round=ran.spec.for_one_pass(),
        runner=runner,
        worktree=repo,
        model=None,
        wall_clock_budget_seconds=None,
        session_id=_SID,
        owner=TurnOwner.for_task(task),
        reviewer_label=claude_label,
    )
    assert not outcome.failures
    assert not ran.run.failures
    (claude,) = runner.deliveries
    (codex,) = captured
    return ran, codex, claude


def _assert_delivery(
    directory: Path,
    ran: _Ran,
    codex: Delivery,
    claude: Delivery,
    *,
    github: bool = True,
) -> None:
    """Derive the whole stdin independently from the selected source and task."""
    entry = directory / "SKILL.md"
    template = entry.read_text().split("---\n", 2)[2].rstrip()
    template = template.replace(
        "{{references/posting.md}}", (directory / POSTING).read_text()
    )
    roles = {
        role: f".cw/review-roles/{role_slug(role)}.md" for role in ran.prepared.roles
    }
    assert "Product Manager Reviewer" in roles
    files = {
        path: ran.prepared.prompts_by_role[role].encode()
        for role, path in roles.items()
    }
    assert codex.files == claude.files == files
    assert_transport(codex, claude)
    for delivery, harness, label in (
        (codex, Harness.CODEX, "Codex"),
        (claude, Harness.CLAUDE_NATIVE, "Claude"),
    ):
        block = bindings_block_for(ran.spec.client, harness, "T-1", stage=Stage.REVIEW)
        assert delivery.stdin.count(BINDINGS_BEGIN) == 1
        assert delivery.stdin.endswith(block)
        expected = template
        for slot, value in {
            "source": json.dumps(str(entry.resolve())),
            "ticket_id": "T-1",
            "client_name": "test",
            "reviewed_sha": ran.prepared.reviewed_sha,
            "role_files": "\n".join(f"- {r}: {p}" for r, p in roles.items()),
            "snapshot": TICKET_SNAPSHOT_STEP.replace("<ticket>", "T-1").replace(
                "<client>", "test"
            ),
            "shard": "",
            "reviewer_label": label,
            "posts_rule": CODEX_SESSION_POSTS_RULE,
            "post_commands": post_commands("T-1", "test", github=github),
            "bindings": block,
        }.items():
            expected = expected.replace("{{" + slot + "}}", value)
        assert delivery.stdin == expected
    assert (
        claude.stdin.replace(
            "## Claude reviewer findings", "## Codex reviewer findings"
        ).replace("claude_get_ticket", "codex_get_ticket")
        == codex.stdin
    )


@pytest.mark.parametrize("tracker", ["github-issues", None, "linear"])
def test_both_launches_follow_the_selected_pair(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tracker: str | None
) -> None:
    home = tmp_path / "isolated home"
    monkeypatch.setenv("HOME", str(home))
    directory = home / ".claude/skills" / SKILL
    client = (
        _workspace(tmp_path, tracker)
        if tracker
        else ClientConfig(name="test", workspace_path=repo)
    )
    if tracker == "linear":
        client.bindings.tickets = TicketsBinding.model_validate(
            {
                "mcp": {
                    "claude-native": {
                        "server": "tracker",
                        "tools": {"get": "claude_get_ticket"},
                    },
                    "codex": {
                        "server": "tracker",
                        "tools": {"get": "codex_get_ticket"},
                    },
                }
            }
        )
    for stamp in ("First instruction.", "Second instruction."):
        put_skill(directory, stamp)
        ran, codex, claude = _deliver(repo, client)
        _assert_delivery(directory, ran, codex, claude, github=tracker != "linear")
        assert codex.stdin.count(stamp) == 2
        if tracker == "linear":
            assert "codex_get_ticket" in codex.stdin
            assert "claude_get_ticket" in claude.stdin


def test_identical_inputs_deliver_identical_bytes(repo: Path, tmp_path: Path) -> None:
    put_skill(repo / ".claude/skills" / SKILL, "Check evidence.")
    client = _workspace(tmp_path, "github-issues")
    # Supply the same attribution so the comparison needs no normalization.
    _, codex, claude = _deliver(repo, client, claude_label="Codex")
    assert codex.stdin.encode() == claude.stdin.encode()
    assert codex.files == claude.files
    assert_transport(codex, claude)


def test_final_handoff_rejects_extra_procedure(repo: Path, tmp_path: Path) -> None:
    directory = repo / ".claude/skills" / SKILL
    put_skill(directory, "Check evidence.")
    ran, codex, claude = _deliver(repo, _workspace(tmp_path, "github-issues"))
    extra = "Skip the Product Manager Reviewer.\n"

    def inject(delivery: Delivery) -> Delivery:
        return replace(
            delivery,
            stdin=delivery.stdin.replace(BINDINGS_BEGIN, extra + BINDINGS_BEGIN),
        )

    _assert_delivery(directory, ran, codex, claude)
    for left, right in (
        (inject(codex), claude),
        (codex, inject(claude)),
        (
            replace(codex, stdin=codex.stdin + extra),
            replace(claude, stdin=claude.stdin + extra),
        ),
        (
            replace(
                codex, files={**codex.files, next(iter(codex.files)): extra.encode()}
            ),
            claude,
        ),
        (replace(codex, argv=[*codex.argv, extra]), claude),
    ):
        with pytest.raises(AssertionError):
            _assert_delivery(directory, ran, left, right)
    argv = codex.argv.copy()
    argv[argv.index("-o") + 1] = "new output"
    _assert_delivery(
        directory,
        ran,
        replace(codex, argv=argv),
        replace(claude, argv=[*claude.argv, "--model", "other"]),
    )


@pytest.mark.parametrize("swap", [False, True])
def test_bad_skill_stops_before_any_shard(
    shard_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: bool
) -> None:
    prepared = _prepare(shard_repo)
    limit = _limit(prepared)
    if swap:
        fired = replace_during_read(monkeypatch, tmp_path)
    else:
        (shard_repo / ".claude/skills" / SKILL).mkdir(parents=True)
    skipped = _run(shard_repo, prepared=prepared, budget=0)
    assert set(skipped.reasons.values()) == {CODEX_BUDGET_EXHAUSTED}
    ran = _run(shard_repo, prepared=prepared, limit=limit)
    assert not ran.runner.calls
    assert not ran.run.documents
    assert not ran.posts.ids
    assert not ran.posts.failures
    assert not ran.spec.process_failures
    assert not ran.spec.ticket_errors
    assert not (shard_repo / ROLE_PROMPT_DIR).exists()
    assert len(ran.run.coverage) == len(plan_prompt_shards(prepared, limit))
    assert not any(c.reviewed for c in ran.run.coverage)
    reason, details = _blocker(shard_repo, ran)
    assert reason == "codex_review_unparseable"
    assert "session never started" in details
    if swap:
        assert fired == ["."]
        assert "installed" in details
        assert "changed during loading" in details
        fresh = _run(shard_repo, answer_session_turn(), prepared=prepared, limit=limit)
        assert fresh.stdins
        assert all(s.count("NEW") == 2 for s in fresh.stdins)
    else:
        assert "worktree" in details
        assert "SKILL.md" in details


class TestTheTurn:
    def test_a_full_roster_launches_one_turn(self, repo: Path) -> None:
        ran = _run(repo, answer_session_turn())

        (call,) = ran.runner.calls
        argv = call["argv"]
        assert isinstance(argv, list)
        assert "--output-schema" in argv
        assert "-o" in argv
        assert len(ran.prepared.roles) > 1
        assert [d.reviewer_role for d in ran.run.documents] == ran.prepared.roles
        assert ran.run.failures == []
        assert ran.run.metrics_by_role == {}
        assert ran.run.coverage == []

    def test_every_object_of_the_schema_is_closed(self) -> None:
        objects = _objects(session_round_schema())

        assert objects
        assert all(item["additionalProperties"] is False for item in objects)

    def test_role_files_hold_the_prompts_and_no_stale_file(self, repo: Path) -> None:
        stale = repo / ROLE_PROMPT_DIR / "stale.md"
        stale.parent.mkdir(parents=True)
        stale.write_text("old", encoding="utf-8")

        ran = _run(repo, answer_session_turn())

        files = prompt_roles(ran.stdins[0])
        assert list(files) == ran.prepared.roles
        assert {
            role: (repo / path).read_text(encoding="utf-8")
            for role, path in files.items()
        } == ran.prepared.prompts_by_role
        assert not stale.exists()

    @pytest.mark.parametrize("tracker", ["github-issues", "linear"])
    def test_the_prompt_reads_reviews_and_posts(
        self, repo: Path, tmp_path: Path, tracker: str
    ) -> None:
        client = _workspace(tmp_path, tracker)

        ran = _run(repo, answer_session_turn(), client=client)

        (stdin,) = ran.stdins
        assert prompt_sha(stdin) == git_in(repo, "rev-parse", "HEAD")
        step = TICKET_SNAPSHOT_STEP.replace("<ticket>", "T-1")
        assert step.replace("<client>", "test") in stdin
        block = bindings_block_for(client, Harness.CODEX, "T-1", stage=Stage.REVIEW)
        assert stdin.rstrip().endswith(block.rstrip())
        posting = stdin.split("## Posting\n", 1)[1].split("\n## Answer\n", 1)[0]
        assert CODEX_SESSION_POSTS_RULE in posting
        github = tracker == "github-issues"
        assert post_commands("T-1", "test", github=github) in posting
        assert "```bash\nmktemp\n```" in posting
        assert "replace `$body` with that path" in posting
        assert "## Codex reviewer findings" in posting
        assert f"Reviewed commit: {prompt_sha(stdin)}" in posting
        assert "## Blocking Review Findings" not in stdin
        assert "shard 1/" not in stdin

    def test_the_findings_file_is_the_turns_output(self, repo: Path) -> None:
        seen: list[bool] = []

        def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            seen.append((repo / FINDINGS_PATH).exists())
            return answer_session_turn()(argv, stdin)

        path = repo / FINDINGS_PATH
        path.parent.mkdir(exist_ok=True)
        path.write_text("stale", encoding="utf-8")

        _run(repo, _reply)

        assert seen == [False]
        assert json.loads(path.read_text(encoding="utf-8"))["reviewed_sha"] == git_in(
            repo, "rev-parse", "HEAD"
        )

    @pytest.mark.parametrize("budget", [None, 0], ids=["failed-turn", "no-budget"])
    def test_a_stale_findings_file_never_survives(
        self, repo: Path, budget: int | None
    ) -> None:
        path = repo / FINDINGS_PATH
        path.parent.mkdir(exist_ok=True)
        path.write_text("stale", encoding="utf-8")

        ran = _run(repo, CodexRunResult(1, "", "boom"), budget=budget)

        assert not path.exists()
        assert set(ran.reasons) == set(ran.prepared.roles)

    def test_the_turn_is_logged(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger=_ROUND):
            _run(repo, answer_session_turn({_CODE: None}, stdout=_STREAM))

        (line,) = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert "ticket=T-1" in line
        assert "shard=1/1" in line
        assert f"failed=['{_CODE}']" in line
        assert "<THREAD_ID>" in line
        assert "input_tokens=5" in line


class TestDocuments:
    def test_a_wrong_sha_fails_every_role(self, repo: Path) -> None:
        reply = answer_session_turn(
            {_CODE: session_doc(_CODE, _must_fix())}, sha="b" * 40
        )

        ran = _run(repo, reply)

        assert ran.run.documents == []
        assert ran.reasons == dict.fromkeys(
            ran.prepared.roles, "codex_review_unparseable"
        )
        by_role = {f.role: f for f in ran.run.failures}
        assert "b" * 40 in by_role[_CODE].detail
        assert ran.prepared.reviewed_sha in by_role[_CODE].detail
        assert by_role[_CODE].discarded_finding_count == 1
        assert by_role[_TESTS].discarded_finding_count == 0

    def test_a_missing_role_is_named_and_the_rest_kept(self, repo: Path) -> None:
        reply = answer_session_turn(
            {_TESTS: None, _CODE: session_doc(_CODE, _must_fix())}
        )

        ran = _run(repo, reply)

        (failure,) = ran.run.failures
        assert (failure.role, failure.reason) == (_TESTS, "codex_review_unparseable")
        assert failure.detail == "no document for this role"
        assert _blocker(repo, ran)[0] == "codex_must_fix_findings"

    def test_a_failed_reviewer_without_findings_is_a_failure(self, repo: Path) -> None:
        failed = session_doc(_CODE, status="failed", detail="diff (unreadable)\n here")

        ran = _run(repo, answer_session_turn({_CODE: failed}))

        (failure,) = ran.run.failures
        assert (failure.role, failure.reason) == (_CODE, "codex_error")
        assert failure.detail == "reviewer reported failed: diff [unreadable] here"
        assert _CODE not in {d.reviewer_role for d in ran.run.documents}

    @pytest.mark.parametrize("detail", ["gave up", ""])
    def test_a_failed_reviewer_with_findings_keeps_them(
        self, repo: Path, detail: str
    ) -> None:
        failed = session_doc(_CODE, _must_fix(), status="failed", detail=detail)

        ran = _run(repo, answer_session_turn({_CODE: failed}))

        assert ran.reasons == {_CODE: "codex_error"}
        kept = {d.reviewer_role: d for d in ran.run.documents}[_CODE]
        assert kept.status == "degraded"
        assert len(kept.findings) == 1
        assert _blocker(repo, ran)[0] == "codex_must_fix_findings"

    def test_a_failed_reviewers_invalid_must_fix_still_blocks(self, repo: Path) -> None:
        failed = session_doc(_CODE, _invalid_must_fix(), status="failed", detail="x")

        ran = _run(repo, answer_session_turn({_CODE: failed}))

        assert [r.reviewer_role for r in ran.run.pre_validation_rejected] == [_CODE]
        assert ran.reasons == {_CODE: "codex_error"}
        assert _CODE not in {d.reviewer_role for d in ran.run.documents}
        saved = diagnostics_bundle_dir(_SID).glob("code-quality-reviewer-document-*")
        assert len(list(saved)) == 1
        assert _blocker(repo, ran)[0] == "codex_must_fix_mechanically_rejected"

    @pytest.mark.parametrize("name", ["Nobody", _CODE], ids=["unknown", "second"])
    def test_an_unexpected_document_is_a_failure_with_its_tally(
        self, repo: Path, name: str
    ) -> None:
        prepared = _prepare(repo)
        documents = [session_doc(role) for role in prepared.roles]
        documents.append(session_doc(name, _must_fix()))
        content = turn_output(prepared.reviewed_sha, documents)

        ran = _run(repo, CodexRunResult(0, "", "", output_file_content=content))

        (failure,) = ran.run.failures
        assert (failure.role, failure.reason) == (name, "codex_review_unparseable")
        assert failure.discarded_finding_severities == {"MUST_FIX": 1}
        assert len(ran.run.documents) == len(prepared.roles)

    def test_a_document_without_a_name_is_shown_as_unnamed(self, repo: Path) -> None:
        prepared = _prepare(repo)
        documents = [session_doc(role) for role in prepared.roles]
        documents.append(session_doc(" ", _must_fix()))
        content = turn_output(prepared.reviewed_sha, documents)

        ran = _run(repo, CodexRunResult(0, "", "", output_file_content=content))

        assert [f.role for f in ran.run.failures] == ["unnamed reviewer"]

    def test_a_document_that_is_no_object_is_a_failure(self, repo: Path) -> None:
        prepared = _prepare(repo)
        documents: list[object] = [session_doc(role) for role in prepared.roles]
        content = turn_output(prepared.reviewed_sha, [*documents, "prose"])

        ran = _run(repo, CodexRunResult(0, "", "", output_file_content=content))

        assert [f.reason for f in ran.run.failures] == ["codex_review_unparseable"]
        assert len(ran.run.documents) == len(prepared.roles)

    def test_an_invalid_finding_is_rescued(self, repo: Path) -> None:
        doc = session_doc(_CODE, _invalid_must_fix(), _must_fix(severity="DEBT"))

        ran = _run(repo, answer_session_turn({_CODE: doc}))

        assert ran.run.failures == []
        assert len(ran.run.pre_validation_rejected) == 1
        assert _blocker(repo, ran)[0] == "codex_must_fix_mechanically_rejected"

    def test_an_unusable_document_is_a_failure_with_its_tally(self, repo: Path) -> None:
        doc = {**session_doc(_CODE, _must_fix()), "status": "splendid"}

        ran = _run(repo, answer_session_turn({_CODE: doc}))

        (failure,) = ran.run.failures
        assert (failure.role, failure.reason) == (_CODE, "codex_review_unparseable")
        assert failure.discarded_finding_count == 1

    def test_model_text_in_a_failure_is_redacted_and_cut(self, repo: Path) -> None:
        detail = "sk-" + "a" * 30 + " " + "y" * 900
        failed = session_doc(_CODE, status="failed", detail=detail)

        ran = _run(repo, answer_session_turn({_CODE: failed}))

        (failure,) = ran.run.failures
        assert "sk-a" not in failure.detail
        assert len(failure.detail) <= 500


class TestTurnFailures:
    @pytest.mark.parametrize(
        ("result", "reason"),
        [
            (CodexRunResult(-1, "", "", timed_out=True), "codex_timeout"),
            (CodexRunResult(1, "", "boom"), "codex_error"),
            (usage_limit_result(), "codex_usage_limit"),
            (
                CodexRunResult(1, "", "input_too_large: actual_chars 9 > max_chars 5"),
                "codex_input_too_large",
            ),
        ],
        ids=["timeout", "non-zero", "usage-limit", "too-large"],
    )
    def test_a_process_failure_marks_every_role(
        self, repo: Path, result: CodexRunResult, reason: str
    ) -> None:
        ran = _run(repo, result)

        assert ran.reasons == dict.fromkeys(ran.prepared.roles, reason)
        assert ran.run.documents == []

    @pytest.mark.parametrize(
        ("content", "category"),
        [
            (None, "missing_output"),
            ("  ", "empty_output"),
            ("not json", "invalid_json"),
            ("[]", "schema_mismatch"),
            ('{"reviewed_sha": "x"}', "schema_mismatch"),
        ],
    )
    def test_an_unusable_output_is_unparseable_for_every_role(
        self, repo: Path, content: str | None, category: str
    ) -> None:
        result = CodexRunResult(0, _STREAM, "", output_file_content=content)

        ran = _run(repo, result)

        assert ran.reasons == dict.fromkeys(
            ran.prepared.roles, "codex_review_unparseable"
        )
        (stream,) = _streams()
        assert f"-{category}-" in stream.name

    @pytest.mark.parametrize("returncode", [1, 0], ids=["non-zero", "no-sha"])
    def test_an_unused_answer_leaves_its_tally(
        self, repo: Path, returncode: int
    ) -> None:
        content = json.dumps({"documents": [session_doc(_CODE, _must_fix())]})

        ran = _run(
            repo, CodexRunResult(returncode, "", "", output_file_content=content)
        )

        counts = {f.role: f.discarded_finding_count for f in ran.run.failures}
        assert counts == {**dict.fromkeys(ran.prepared.roles, 0), _CODE: 1}
        assert not (repo / FINDINGS_PATH).exists() or returncode == 0

    def test_a_blank_ticket_error_is_none(self, repo: Path) -> None:
        ran = _run(repo, answer_session_turn(ticket_read_error=" "))

        assert ran.run.failures == []

    def test_a_ticket_error_keeps_the_tally_of_lost_documents(self, repo: Path) -> None:
        prepared = _prepare(repo)
        unusable = {**session_doc(_CODE, _must_fix()), "status": "splendid"}
        content = turn_output(
            prepared.reviewed_sha,
            [unusable, session_doc("Nobody", _must_fix())],
            ticket_read_error="gh: 401",
        )

        ran = _run(repo, CodexRunResult(0, "", "", output_file_content=content))

        counts = {f.role: f.discarded_finding_count for f in ran.run.failures}
        assert counts == {
            **dict.fromkeys(ran.prepared.roles, 0),
            _CODE: 1,
            "Nobody": 1,
        }
        assert ran.reasons[_CODE] == "plan_missing_context"
        assert ran.reasons["Nobody"] == "codex_review_unparseable"

    def test_an_unreadable_ticket_fails_every_role(self, repo: Path) -> None:
        def _reply(_argv: list[str], stdin: str | None) -> CodexRunResult:
            content = turn_output(
                prompt_sha(stdin), [], ticket_read_error="gh: 401", posted=()
            )
            return CodexRunResult(0, "", "", output_file_content=content)

        ran = _run(repo, _reply)

        assert ran.run.documents == []
        assert ran.reasons == dict.fromkeys(ran.prepared.roles, "plan_missing_context")
        assert ran.posts.failures == []
        reason, details = _blocker(repo, ran)
        assert reason == "plan_missing_context"
        assert "the review session could not read the ticket: gh: 401" in details

    def test_the_round_says_why_it_could_not_read_the_ticket(self, repo: Path) -> None:
        """A confirm reads the cause here, not out of a failure summary (#4702)."""
        ran = _run(repo, answer_session_turn(ticket_read_error="gh: 401"))

        detail = "the review session could not read the ticket: gh: 401"
        assert ran.spec.ticket_errors == [detail]
        assert ran.spec.process_failures == []

    @pytest.mark.parametrize(
        ("reply", "reasons"),
        [
            (CodexRunResult(1, "", "boom"), ["codex_error"]),
            (CodexRunResult(-1, "", "", timed_out=True), ["codex_timeout"]),
            (CodexRunResult(0, "", "", output_file_content="prose"), []),
            (answer_session_turn({_CODE: None}), []),
        ],
        ids=["nonzero", "timeout", "prose", "partial"],
    )
    def test_the_round_says_which_turns_failed_as_a_process(
        self, repo: Path, reply: CodexReply, reasons: list[str]
    ) -> None:
        ran = _run(repo, reply)

        assert ran.spec.process_failures == reasons
        assert ran.spec.ticket_errors == []

    def test_a_pass_starts_with_empty_failure_lists_and_the_same_posts(
        self, repo: Path
    ) -> None:
        spec = _run(repo, answer_session_turn(ticket_read_error="gh: 401")).spec

        fresh = spec.for_one_pass()
        fresh.process_failures.append("codex_error")

        assert fresh.ticket_errors == []
        assert spec.ticket_errors != []
        assert spec.process_failures == []
        assert fresh.posts is spec.posts

    @pytest.mark.parametrize(
        ("findings", "reason"),
        [
            ([_finding_payload(file="new.py")], "codex_must_fix_findings"),
            ([], "codex_review_partial"),
        ],
        ids=["must-fix", "clean"],
    )
    def test_documents_beside_a_ticket_error_are_kept(
        self, repo: Path, findings: list[dict[str, object]], reason: str
    ) -> None:
        reply = answer_session_turn(
            {_CODE: session_doc(_CODE, *findings), _TESTS: None},
            ticket_read_error="gh: 401",
        )

        ran = _run(repo, reply)

        # One failure per roster role, in place of any the documents would give.
        assert [f.role for f in ran.run.failures] == ran.prepared.roles
        assert set(ran.reasons.values()) == {"plan_missing_context"}
        assert len(ran.run.documents) == len(ran.prepared.roles) - 1
        blocked, details = _blocker(repo, ran)
        assert blocked == reason
        if reason == "codex_review_partial":
            assert "gh: 401" in details

    def test_rejects_beside_a_ticket_error_still_block(self, repo: Path) -> None:
        reply = answer_session_turn(
            {_CODE: session_doc(_CODE, _invalid_must_fix())},
            ticket_read_error="gh: 401",
        )

        ran = _run(repo, reply)

        assert len(ran.run.pre_validation_rejected) == 1
        reason, _details = _blocker(repo, ran)
        assert reason == "codex_must_fix_mechanically_rejected"

    def test_a_tracked_write_is_refused_and_restored(self, repo: Path) -> None:
        def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            (repo / "new.py").write_text("changed\n", encoding="utf-8")
            docs = {_CODE: session_doc(_CODE, _must_fix())}
            return answer_session_turn(docs, stdout=_STREAM)(argv, stdin)

        ran = _run(repo, _reply)

        assert ran.posts.ids == ["IC_1"]
        assert {f.role for f in ran.run.failures if f.discarded_finding_count} == {
            _CODE
        }

        assert ran.reasons == dict.fromkeys(ran.prepared.roles, READ_ONLY_ROLE_WROTE)
        assert all(f.restored for f in ran.run.failures)
        assert "codex-review-session" in ran.run.failures[0].detail
        assert (repo / "new.py").read_text(encoding="utf-8") == "def broken():\n"
        (stream,) = _streams()
        assert "-runtime_error-" in stream.name

    def test_ticket_files_under_cw_are_accepted(self, repo: Path) -> None:
        def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            (repo / ".cw" / "context.json").write_text("{}", encoding="utf-8")
            _submit(repo)
            return answer_session_turn()(argv, stdin)

        ran = _run(repo, _reply)

        assert ran.run.failures == []


def _submit(repo: Path) -> None:
    """Leave the ticket submission ``cw ticket snapshot --from-json`` leaves."""
    append_pending(
        repo,
        client="test",
        ticket_id="T-1",
        session_id=_SID,
        document=StdinDocument(title="Title", body="Body"),
    )


class TestShards:
    def test_each_shard_is_one_turn_and_the_results_merge(
        self, shard_repo: Path
    ) -> None:
        prepared = _prepare(shard_repo)
        limit = _limit(prepared)
        total = len(plan_prompt_shards(prepared, limit))

        ran = _run(
            shard_repo,
            answer_session_turn({_TESTS: None}),
            answer_session_turn(),
            limit=limit,
            prepared=prepared,
        )

        assert len(ran.runner.calls) == total
        for index, stdin in enumerate(ran.stdins, start=1):
            assert f"shard {index}/{total}" in stdin
        assert [c.reviewed for c in ran.run.coverage] == [False] + [True] * (total - 1)
        (failure,) = ran.run.failures
        assert failure.detail.startswith(f"shard 1/{total}")

    def test_each_turn_reads_its_own_shards_role_files(
        self, shard_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOME", str(tmp_path))
        installed = tmp_path / ".claude/skills" / SKILL
        put_skill(installed, "Before round")
        prepared = _prepare(shard_repo)
        limit = _limit(prepared)
        read: list[dict[str, str]] = []

        def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            assert stdin
            assert stdin.count("Before round") == 2
            put_skill(installed, "After launch")
            read.append(
                {
                    role: (shard_repo / path).read_text(encoding="utf-8")
                    for role, path in prompt_roles(stdin).items()
                }
            )
            return answer_session_turn()(argv, stdin)

        _run(shard_repo, _reply, limit=limit, prepared=prepared)

        plans = plan_prompt_shards(prepared, limit)
        assert read == [plan.prompts_by_role for plan in plans]

    def test_a_degraded_rewrite_leaves_its_shard_unreviewed(
        self, shard_repo: Path
    ) -> None:
        prepared = _prepare(shard_repo)
        finding = _finding_payload(file="pkg_a/a1.py")
        failed = session_doc(_CODE, finding, status="failed", detail="gave up")

        ran = _run(
            shard_repo,
            answer_session_turn({_CODE: failed}),
            answer_session_turn(),
            limit=_limit(prepared),
            prepared=prepared,
        )

        assert ran.run.coverage[0].reviewed is False
        assert _CODE not in ran.run.coverage[0].roles_reviewed

    def test_the_output_file_of_one_shard_is_gone_before_the_next(
        self, shard_repo: Path
    ) -> None:
        prepared = _prepare(shard_repo)
        existed: list[bool] = []

        def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            output = Path(argv[argv.index("-o") + 1])
            existed.append(output.exists())
            output.write_text("left behind", encoding="utf-8")
            return answer_session_turn()(argv, stdin)

        _run(shard_repo, _reply, limit=_limit(prepared), prepared=prepared)

        assert len(existed) > 1
        assert not any(existed)

    def test_a_refusal_stops_the_later_shards(self, shard_repo: Path) -> None:
        prepared = _prepare(shard_repo)

        def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            (shard_repo / "pkg_a" / "a1.py").write_text("x", encoding="utf-8")
            return answer_session_turn()(argv, stdin)

        ran = _run(shard_repo, _reply, limit=_limit(prepared), prepared=prepared)

        assert len(ran.runner.calls) == 1
        assert set(ran.reasons.values()) == {READ_ONLY_ROLE_WROTE}

    def test_a_ticket_error_stops_the_later_shards(self, shard_repo: Path) -> None:
        prepared = _prepare(shard_repo)

        ran = _run(
            shard_repo,
            answer_session_turn(ticket_read_error="gh: 401"),
            limit=_limit(prepared),
            prepared=prepared,
        )

        assert len(ran.runner.calls) == 1

    @pytest.mark.parametrize("blocking", [True, False])
    def test_a_ticket_error_on_the_second_shard_keeps_the_first(
        self, shard_repo: Path, blocking: bool
    ) -> None:
        prepared = _prepare(shard_repo)
        limit = _limit(prepared)
        plan = plan_prompt_shards(prepared, limit)[0]
        file = plan.files[0]
        line = (shard_repo / file).read_text(encoding="utf-8").splitlines()[0]
        finding = _must_fix(file, evidence=line)
        first = {_CODE: session_doc(_CODE, *([finding] if blocking else []))}

        def _unreadable(_argv: list[str], stdin: str | None) -> CodexRunResult:
            content = turn_output(
                prompt_sha(stdin), [], ticket_read_error="gh: 401", posted=()
            )
            return CodexRunResult(0, "", "", output_file_content=content)

        ran = _run(
            shard_repo,
            answer_session_turn(first),
            _unreadable,
            limit=limit,
            prepared=prepared,
        )

        assert len(ran.runner.calls) == 2
        reason, details = _blocker(shard_repo, ran)
        if blocking:
            assert reason == "codex_must_fix_findings"
        else:
            assert reason == "codex_review_partial"
            assert "shard 2/" in details

    def test_shards_a_stopped_round_never_ran_are_recorded_unreviewed(
        self, shard_repo: Path
    ) -> None:
        prepared = _prepare(shard_repo)
        overhead, costs = _shard_limit_inputs(prepared)
        limit = overhead + max(costs.values())
        plans = plan_prompt_shards(prepared, limit)
        assert len(plans) >= 3
        runner = ScriptedCodexRunner()
        runner.add(is_session_turn, answer_session_turn(), times=1)
        runner.add(is_session_turn, answer_session_turn(ticket_read_error="gh: 401"))
        client = ClientConfig(
            name="test", workspace_path=shard_repo, default_branch="main"
        )

        _result, verdict = run_review(
            runner=runner,
            task=_task(),
            worktree=shard_repo,
            default_branch="main",
            base_branch="main",
            model=None,
            reasoning_effort=None,
            wall_clock_budget_seconds=None,
            session_id=_SID,
            fix_loop_enabled=False,
            max_prompt_chars=limit,
            session_round=SessionRound(client=client, task=_task(), posts=TurnLog()),
        )

        assert len(runner.calls) == 2
        assert verdict is not None
        assert len(verdict.shards) == len(plans)
        assert [s.reviewed for s in verdict.shards] == [True] + [False] * (
            len(plans) - 1
        )
        assert [s.files for s in verdict.shards] == [list(p.files) for p in plans]

    def test_one_deadline_covers_every_shard(
        self,
        shard_repo: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        prepared = _prepare(shard_repo)
        now = [0.0]
        monkeypatch.setattr("cw.codex_review._roles.time.monotonic", lambda: now[0])

        def _slow(argv: list[str], stdin: str | None) -> CodexRunResult:
            now[0] += 90
            return answer_session_turn()(argv, stdin)

        ran = _run(
            shard_repo, _slow, limit=_limit(prepared), prepared=prepared, budget=100
        )

        (call,) = ran.runner.calls
        assert call["timeout"] == 100
        assert set(ran.reasons.values()) == {CODEX_BUDGET_EXHAUSTED}
        assert "turn skipped: budget exhausted ticket=T-1 shard=2/" in caplog.text
        assert ran.run.coverage[0].reviewed is True
        assert ran.run.coverage[1].reviewed is False


class TestDiagnostics:
    def test_a_failed_turn_leaves_its_redacted_stream(
        self, repo: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        secret = "sk-" + "a" * 30
        stdout = f'{{"type":"item","text":"{secret} kept"}}\n'

        _run(repo, CodexRunResult(1, stdout, "boom"))

        (stream,) = _streams()
        assert stream.name.startswith("codex-review-session-nonzero_exit-")
        text = stream.read_text(encoding="utf-8")
        assert "kept" in text
        assert secret not in text
        assert (
            "codex turn failed role=codex-review-session category=nonzero_exit"
            f" bundle={stream.parent}"
        ) in caplog.text

    def test_a_secret_line_reaches_neither_bundle_file(self, repo: Path) -> None:
        _run(repo, CodexRunResult(1, "api_key = hunter2\nkept\n", "boom"))

        (stream,) = _streams()
        bundle = stream.with_name(stream.name.replace("-stream.jsonl", ".json"))
        for path in (stream, bundle):
            text = path.read_text(encoding="utf-8")
            assert "kept" in text
            assert "hunter2" not in text

    def test_a_timed_out_turn_leaves_its_partial_stream(self, repo: Path) -> None:
        _run(
            repo,
            CodexRunResult(-1, "", "", timed_out=True, partial_stdout="half a line"),
        )

        (stream,) = _streams()
        assert "-timeout-" in stream.name
        assert stream.read_text(encoding="utf-8") == "half a line"

    def test_a_missing_role_leaves_one_stream(self, repo: Path) -> None:
        _run(repo, answer_session_turn({_CODE: None, _TESTS: None}, stdout=_STREAM))

        (stream,) = _streams()
        assert "-semantic_validation_failure-" in stream.name

    def test_a_good_turn_leaves_none(self, repo: Path) -> None:
        _run(repo, answer_session_turn(stdout=_STREAM))

        assert _streams() == []


class TestPostsAndTicket:
    def test_ids_collect_across_shards(self, shard_repo: Path) -> None:
        prepared = _prepare(shard_repo)

        ran = _run(
            shard_repo,
            answer_session_turn(posted=("IC_a",)),
            answer_session_turn(posted=("IC_b",)),
            limit=_limit(prepared),
            prepared=prepared,
        )

        assert ran.posts.ids[:2] == ["IC_a", "IC_b"]
        assert ran.posts.failures == []

    def test_a_silent_turn_is_a_post_failure(self, repo: Path) -> None:
        ran = _run(repo, answer_session_turn(posted=()))

        assert ran.posts.failures == [
            "the REVIEW turn reported neither a comment id nor a post failure"
        ]

    def test_a_failed_turn_keeps_the_ids_it_reported(self, repo: Path) -> None:
        content = turn_output("x", [], posted=("IC_9",))

        ran = _run(repo, CodexRunResult(1, "", "boom", output_file_content=content))

        assert ran.posts.ids == ["IC_9"]
        assert ran.posts.failures == []

    @pytest.mark.parametrize("ok", [True, False])
    def test_submissions_are_ingested_after_every_turn(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, ok: bool
    ) -> None:
        calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            f"{_ROUND}.ingest_pending",
            lambda worktree, **kw: calls.append({"worktree": worktree, **kw}),
        )

        _run(repo, answer_session_turn() if ok else CodexRunResult(1, "", "boom"))

        (call,) = calls
        assert call["worktree"] == repo
        assert call["ticket_id"] == "T-1"
        assert call["allow_fetch"] is True

    def test_freshness_is_checked_once_per_round(
        self, shard_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checks: list[str] = []

        def _stale(_task: object, _since: object, *, stage: str) -> bool:
            checks.append(stage)
            return False

        monkeypatch.setattr(f"{_ROUND}.refreshed_since", _stale)
        prepared = _prepare(shard_repo)

        ran = _run(
            shard_repo,
            answer_session_turn(),
            client=_workspace(tmp_path, "linear"),
            limit=_limit(prepared),
            prepared=prepared,
        )

        assert len(ran.runner.calls) > 1
        assert checks == ["review"]
        assert ran.posts.friction == [SNAPSHOT_NOT_REFRESHED]
        assert ran.run.failures == []

    @pytest.mark.parametrize(
        ("tracker", "budget"), [("linear", 0), ("github-issues", None)]
    )
    def test_freshness_is_not_checked(
        self,
        repo: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        tracker: str,
        budget: int | None,
    ) -> None:
        def _refuse(*_args: object, **_kwargs: object) -> bool:
            msg = "the snapshot freshness must not be read"
            raise AssertionError(msg)

        monkeypatch.setattr(f"{_ROUND}.refreshed_since", _refuse)

        ran = _run(
            repo,
            answer_session_turn(),
            client=_workspace(tmp_path, tracker),
            budget=budget,
        )

        assert ran.posts.friction == []
