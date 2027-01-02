"""One codex review session per round (#4603), through the loop and the thread.

The parity tests give the same reviewer documents to the per-role path and to the
one-turn path and compare what comes out. The background tests drive
``cw.codex_background._run_codex_review_and_complete`` over a real tmp git repo.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from cw.auto_dev_result import AutoDevResult
from cw.claude_review import ClaudeRunResult
from cw.codex_background import _review_and_confirm, _run_codex_review_and_complete
from cw.codex_background_session import session_round_for
from cw.codex_fix_loop import run_review_with_fix_loop
from cw.codex_plan._turn_io import TurnLog
from cw.codex_review import (
    SessionRound,
    run_review,
    synthesize_codex_review_result,
)
from cw.codex_review._session_prompt import ROLE_PROMPT_DIR
from cw.codex_review._session_round import SNAPSHOT_NOT_REFRESHED
from cw.codex_review_persist import (
    REVIEW_UNPARSEABLE_ARTIFACT_RELATIVE_PATH,
    REVIEW_VERDICT_COMMENT_RELATIVE_PATH,
)
from cw.codex_runner import CodexRunResult
from cw.config import load_state
from cw.dev_queue import load_dev_queue
from cw.events import read_events
from cw.gh.issues import RESOLUTIONS_MARKER
from cw.models import (
    ClientConfig,
    LaneConfig,
    OrchestratorEventType,
    Stage,
    TicketTask,
)
from cw.models.client import ReviewConfig
from cw.review_convergence import LEDGER_RELATIVE_PATH, load_ledger
from cw.review_finding_dispositions import FindingDisposition, _disposition_key
from cw.review_findings import REVIEW_VERDICT_JSON_RELATIVE_PATH
from cw.stage_preamble import CW_POSTS_RULE, REVIEW_SUBAGENT_POSTS_RULE
from cw.ticket_snapshot import (
    DEFAULT_SNAPSHOT_CONTEXT,
    SnapshotContext,
    StdinDocument,
    append_pending,
    refreshed_since,
    write_snapshot,
)
from tests._claude_review_helpers import RoleAwareClaudeRunner, review_envelope
from tests._codex_review_helpers import (
    _FIX_NOOP,
    SERVED_LOGIN,
    _doc_json,
    _finding_payload,
    _is_fix_argv,
    exclude_cw_dir,
    seed_codex_stage_run,
)
from tests._shared.bindings_builders import bindings_linear_mcp
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.outbox_builders import entries_for
from tests._shared.review_builders import _make_constraint
from tests._shared.session_round import (
    SessionClaudeRunner,
    is_session_turn,
    prompt_roles,
    prompt_sha,
    session_doc,
    turn_output,
)
from tests._shared.ticket_context import (
    make_comment,
    make_snapshot_from,
    write_context_json,
)
from tests._tool_fakes import ScriptedCodexRunner, WritingReply

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from cw.review_findings import ReviewVerdict
    from cw.ticket_snapshot import TicketSnapshot

_CODE = "Code Quality Reviewer"
_TESTS = "SysAdmin Reviewer"
_PM = "Product Manager Reviewer"
_ROLE_LINE = re.compile(r"\A# Reviewer Role: (.+)")
_FIXED = "def fixed():\n    return 1\n"
_CONSTRAINT = "Do not touch the `widget_registry` table."

type _Docs = Mapping[str, dict[str, Any]]


def _finding(**overrides: Any) -> dict[str, object]:
    extra = {k: overrides.pop(k) for k in list(overrides) if k in _MARKERS}
    payload = _finding_payload(file="new.py", line_start=1, line_end=1, **overrides)
    return {**payload, **extra}


_MARKERS = ("evidence_gap", "contests_decision")


class _Reviewers:
    """Answers either review path with the same documents, round by round.

    *rounds* maps a role to its document; a role left out is clean, and the last
    round answers every later one. *on_turn* runs inside each session turn.
    """

    def __init__(
        self,
        *rounds: _Docs,
        fix: Mapping[str, str] | None = None,
        on_turn: Callable[[], None] | None = None,
        **output: Any,
    ) -> None:
        self._rounds = rounds or ({},)
        self._seen: dict[str, int] = {}
        self._on_turn = on_turn
        self._output = output
        self.runner = (
            ScriptedCodexRunner()
            .add(
                lambda argv, _stdin: _is_fix_argv(argv),
                WritingReply(fix or {}, _FIX_NOOP),
            )
            .add(is_session_turn, self._session)
            .add(lambda _argv, stdin: _role_of(stdin) is not None, self._role)
        )

    def _document(self, role: str, key: str) -> dict[str, Any]:
        index = min(self._seen.get(key, 0), len(self._rounds) - 1)
        return self._rounds[index].get(role, session_doc(role))

    def _count(self, key: str) -> None:
        self._seen[key] = self._seen.get(key, 0) + 1

    def _session(self, _argv: list[str], stdin: str | None) -> CodexRunResult:
        if self._on_turn is not None:
            self._on_turn()
        documents = [self._document(role, "turn") for role in prompt_roles(stdin)]
        self._count("turn")
        content = turn_output(prompt_sha(stdin), documents, **self._output)
        return CodexRunResult(0, "", "", output_file_content=content)

    def _role(self, _argv: list[str], stdin: str | None) -> CodexRunResult:
        role = _role_of(stdin)
        assert role is not None
        document = self._document(role, role)
        self._count(role)
        return CodexRunResult(0, "", "", output_file_content=json.dumps(document))

    @property
    def stdins(self) -> list[str]:
        """The stdin of every review turn, fix turns left out."""
        return [
            str(call["stdin"])
            for call in self.runner.calls
            if not _is_fix_argv(_argv(call))
        ]

    @property
    def fix_stdins(self) -> list[str]:
        return [
            str(call["stdin"])
            for call in self.runner.calls
            if _is_fix_argv(_argv(call))
        ]


def _argv(call: Mapping[str, object]) -> list[str]:
    argv = call["argv"]
    assert isinstance(argv, list)
    return argv


def _role_of(stdin: str | None) -> str | None:
    match = _ROLE_LINE.match(stdin or "")
    return None if match is None else match.group(1)


@pytest.fixture(autouse=True)
def _no_real_gh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cw.ticket_snapshot._binding.resolve_operator_login", lambda *_a, **_k: "op"
    )
    monkeypatch.setattr(
        "cw.ticket_snapshot._fetch.fetch_issue_snapshot", lambda *_a, **_k: None
    )
    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")


@pytest.fixture
def worktree(
    tmp_config_dir: Path, make_worktree_with_change: Callable[..., Path]
) -> Path:
    return _worktree(make_worktree_with_change, "wt-flow")


def _worktree(make: Callable[..., Path], name: str) -> Path:
    path = make(name, filename="new.py", content="def broken():\n")
    exclude_cw_dir(path, (".cw/", ".claude/"))
    return path


def _client(
    worktree: Path,
    *,
    tracker: str | None = "github-issues",
    operator_ids: tuple[str, ...] = (),
    fix_loop: bool = False,
    per_role: bool | None = None,
    **fields: Any,
) -> ClientConfig:
    """A client whose tracker configuration lives outside *worktree*."""
    root = worktree.parent / f"ws-{tracker}"
    root.mkdir(exist_ok=True)
    if tracker is not None:
        _write_tracker_config(root, tracker)
    if operator_ids:
        fields["bindings"] = bindings_linear_mcp(operator_ids=operator_ids)
    return ClientConfig(
        name="test",
        workspace_path=root,
        default_branch="main",
        lanes=[
            LaneConfig(
                name="default",
                codex_fix_loop_enabled=fix_loop,
                codex_review_per_role=per_role,
            )
        ],
        **fields,
    )


def _seed(worktree: Path, **updates: object) -> TicketTask:
    seed_codex_stage_run(
        worktree=worktree, task_updates={"scope_hint": "small", **updates}
    )
    return load_dev_queue().tasks[0]


def _background(
    worktree: Path, client: ClientConfig, reviewers: _Reviewers, **updates: object
) -> AutoDevResult:
    """Run the background unit and return the persisted result."""
    task = _seed(worktree, **updates)
    _run_codex_review_and_complete(
        runner=reviewers.runner,
        task=task,
        worktree=worktree,
        client=client,
        wall_clock_budget_seconds=None,
        sid="sess-1",
        sess_name="test/auto-dev/T-1",
        config_model=None,
        config_reasoning_effort=None,
    )
    return AutoDevResult.model_validate(load_state().sessions[0].last_result)


def _outcome(result: AutoDevResult, verdict: ReviewVerdict | None) -> dict[str, object]:
    """What a round decided, without its telemetry."""
    assert verdict is not None
    dumped = verdict.model_dump(mode="json")
    return {
        "status": result.status,
        "blocker": None if result.blocker is None else result.blocker.reason,
        "review": result.review.model_dump(mode="json"),
        "health": result.health.model_dump(mode="json"),
        **{k: dumped[k] for k in ("accepted", "rejected", "must_fix", "blocking")},
    }


def _settled(finding: Mapping[str, object], sha: str) -> dict[str, FindingDisposition]:
    key = _disposition_key(str(finding["file"]), str(finding["summary"]))
    assert key is not None
    return {
        key: FindingDisposition(
            outcome="REJECTED",
            rationale="settled",
            recorded_at="2026-08-16T00:00:00Z",
            actor="octocat",
            reviewed_sha=sha,
            summary=str(finding["summary"]),
        )
    }


class TestParity:
    @pytest.mark.parametrize(
        ("findings", "settled", "blocker"),
        [
            ([], False, None),
            ([_finding()], False, "codex_must_fix_findings"),
            ([_finding(severity="SHOULD_FIX"), _finding(severity="DEBT")], False, None),
            (
                [{**_finding(), "confidence": "BOGUS"}],
                False,
                "codex_must_fix_mechanically_rejected",
            ),
            ([_finding()], True, None),
            (
                [_finding(evidence_gap="no network")],
                False,
                "review_operator_actionable",
            ),
            (
                [_finding(contests_decision="the decision loses data")],
                False,
                "review_operator_actionable",
            ),
        ],
        ids=["clean", "must-fix", "notes", "rescued", "settled", "gap", "contest"],
    )
    def test_the_same_documents_give_the_same_result(
        self,
        worktree: Path,
        findings: list[dict[str, object]],
        settled: bool,
        blocker: str | None,
    ) -> None:
        write_context_json(worktree, {"ticket_title": "T", "ticket_body": "B"})
        updates: dict[str, object] = {}
        if settled:
            head = git_in(worktree, "rev-parse", "HEAD")
            updates["finding_dispositions"] = _settled(findings[0], head)
        task = _seed(worktree, **updates)
        client = _client(worktree)
        outcomes = []
        with patch(
            "cw.codex_review.core.synthesize_codex_review_result",
            wraps=synthesize_codex_review_result,
        ) as synthesize:
            for session_round in (None, SessionRound(client, task, TurnLog())):
                reviewers = _Reviewers({_CODE: session_doc(_CODE, *findings)})
                result, verdict = run_review(
                    runner=reviewers.runner,
                    task=task,
                    worktree=worktree,
                    default_branch="main",
                    base_branch="main",
                    model=None,
                    reasoning_effort=None,
                    wall_clock_budget_seconds=None,
                    session_id="sess-1",
                    fix_loop_enabled=False,
                    session_round=session_round,
                )
                outcomes.append(_outcome(result, verdict))

        per_role, one_turn = outcomes
        assert one_turn == per_role
        assert per_role["blocker"] == blocker
        assert synthesize.call_count == 2

    def test_the_fix_loop_runs_the_same_way(
        self, tmp_config_dir: Path, make_worktree_with_change: Callable[..., Path]
    ) -> None:
        outcomes = []
        for name in ("per-role", "one-turn"):
            worktree = _worktree(make_worktree_with_change, f"wt-{name}")
            write_context_json(worktree, {"ticket_title": "T", "ticket_body": "B"})
            task = _seed(worktree)
            reviewers = _Reviewers(
                {_CODE: session_doc(_CODE, _finding())}, {}, fix={"new.py": _FIXED}
            )
            session = (
                SessionRound(_client(worktree), task, TurnLog())
                if name == "one-turn"
                else None
            )
            result, verdict = _loop(worktree, task, reviewers, session_round=session)
            assert result.status == "stage_complete"
            outcome = _outcome(result, verdict)
            review = result.review.model_dump(mode="json")
            # Each path has its own worktree, so its own reviewed head.
            outcomes.append(
                {
                    **outcome,
                    "review": {**review, "reviewed_sha": None},
                    "accepted": None,
                    "commits": git_in(worktree, "rev-list", "--count", "main..HEAD"),
                }
            )

        assert outcomes[0] == outcomes[1]
        assert result.review.fix_cycles_used == 1

    def test_the_delta_re_review_keeps_the_session_prompts(
        self, worktree: Path
    ) -> None:
        task = _seed(worktree)
        client = _client(worktree, tracker="linear")
        reviewers = _Reviewers(
            {_CODE: session_doc(_CODE, _finding())}, {}, fix={"new.py": _FIXED}
        )

        _loop(
            worktree,
            task,
            reviewers,
            session_round=SessionRound(client, task, TurnLog()),
        )

        assert len(reviewers.stdins) == 2
        roles = prompt_roles(reviewers.stdins[1])
        assert _PM in roles
        for path in roles.values():
            text = (worktree / path).read_text(encoding="utf-8")
            assert "fixed" in text
            assert REVIEW_SUBAGENT_POSTS_RULE in text
            assert CW_POSTS_RULE not in text
            assert "`-o`" not in text

    def test_clean_mode_records_the_same_ledger(
        self, tmp_config_dir: Path, make_worktree_with_change: Callable[..., Path]
    ) -> None:
        rounds = []
        for per_role in (True, False):
            worktree = _worktree(make_worktree_with_change, f"wt-clean-{per_role}")
            write_context_json(worktree, {"ticket_title": "T", "ticket_body": "B"})
            client = _client(
                worktree,
                fix_loop=True,
                per_role=per_role,
                review=ReviewConfig(convergence="clean"),
            )
            reviewers = _Reviewers(
                {_CODE: session_doc(_CODE, _finding())}, {}, fix={"new.py": _FIXED}
            )
            claude = _claude_clean if per_role else SessionClaudeRunner
            with patch("cw.codex_background.RealClaudeRunner", claude):
                result = _background(worktree, client, reviewers)
            assert result.status == "stage_complete"
            ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
            assert ledger is not None
            rounds.append(
                [
                    (r.kind, r.backend, r.new_accepted, sorted(r.roster))
                    for r in ledger.rounds
                ]
            )

        assert rounds[0] == rounds[1]
        assert len(rounds[0]) == 3

    def test_a_partial_first_round_stays_partial(self, worktree: Path) -> None:
        """The #4153 shape: a clean delta does not cover what cycle 0 missed."""
        reviewers = _Reviewers(
            {
                _CODE: session_doc(_CODE, _finding()),
                _TESTS: session_doc(_TESTS, status="failed", detail="no output"),
            },
            {},
            fix={"new.py": _FIXED},
        )

        result = _background(worktree, _client(worktree, fix_loop=True), reviewers)

        assert result.blocker is not None
        assert result.blocker.reason == "codex_review_partial"
        assert _TESTS in result.blocker.details


def _claude_clean() -> RoleAwareClaudeRunner:
    return RoleAwareClaudeRunner(
        lambda role: ClaudeRunResult(0, review_envelope(_doc_json(role=role)), "")
    )


def _claude_must_fix() -> RoleAwareClaudeRunner:
    return RoleAwareClaudeRunner(
        lambda role: ClaudeRunResult(
            0, review_envelope(_doc_json(role=role, findings=[_finding()])), ""
        )
    )


def _loop(
    worktree: Path,
    task: TicketTask,
    reviewers: _Reviewers,
    *,
    session_round: SessionRound | None,
    snapshots: SnapshotContext = DEFAULT_SNAPSHOT_CONTEXT,
) -> tuple[AutoDevResult, ReviewVerdict | None]:
    return run_review_with_fix_loop(
        runner=reviewers.runner,
        task=task,
        worktree=worktree,
        default_branch="main",
        base_branch="main",
        model=None,
        reasoning_effort=None,
        wall_clock_budget_seconds=None,
        session_id="sess-1",
        fix_loop_enabled=True,
        session_round=session_round,
        snapshots=snapshots,
    )


def _resolutions(author: str = SERVED_LOGIN, **overrides: Any) -> TicketSnapshot:
    heading = "## Pre-flight Resolutions (operator)"
    body = f"{RESOLUTIONS_MARKER}\n{heading}\n\n1. {_CONSTRAINT}"
    return make_snapshot_from([make_comment(body=body, author_id=author)], **overrides)


class TestConstraints:
    def test_a_comment_recorded_during_the_turn_binds_the_fix(
        self, worktree: Path
    ) -> None:
        task = _seed(worktree)
        reads: list[TicketSnapshot] = []

        def _resolve(_task: TicketTask, _stage: str) -> TicketSnapshot:
            reads.append(_resolutions() if reads else make_snapshot_from([]))
            return reads[-1]

        reviewers = _Reviewers(
            {_CODE: session_doc(_CODE, _finding())}, {}, fix={"new.py": _FIXED}
        )

        result, _verdict = _loop(
            worktree,
            task,
            reviewers,
            session_round=SessionRound(_client(worktree), task, TurnLog()),
            snapshots=SnapshotContext(
                operator_login=SERVED_LOGIN, github=True, resolve=_resolve
            ),
        )

        assert result.review.operator_constraints_source == "comment"
        assert "widget_registry" in reviewers.fix_stdins[0]

    def test_row_constraints_and_settlements_reach_the_role_files(
        self, worktree: Path
    ) -> None:
        settled = _finding(summary="A finding settled long ago")
        head = git_in(worktree, "rev-parse", "HEAD")

        _background(
            worktree,
            _client(worktree),
            _Reviewers(),
            operator_constraints=[_make_constraint(_CONSTRAINT)],
            finding_dispositions=_settled(settled, head),
        )

        files = list((worktree / ROLE_PROMPT_DIR).iterdir())
        assert files
        for path in files:
            text = path.read_text(encoding="utf-8")
            assert _CONSTRAINT in text
            assert "a finding settled long ago" in text.lower()


class TestLane:
    @pytest.mark.parametrize("per_role", [None, False])
    def test_a_lane_runs_one_turn_by_default(
        self, worktree: Path, per_role: bool | None, caplog: pytest.LogCaptureFixture
    ) -> None:
        reviewers = _Reviewers()

        with caplog.at_level(logging.INFO):
            result = _background(
                worktree, _client(worktree, per_role=per_role), reviewers
            )

        assert result.status == "stage_complete"
        assert len(reviewers.stdins) == 1
        assert is_session_turn([], reviewers.stdins[0])
        assert "codex review round mode=one_turn ticket=T-1" in caplog.text

    def test_a_per_role_lane_is_unchanged(self, worktree: Path) -> None:
        reviewers = _Reviewers()

        with patch(
            "cw.ticket_snapshot._binding.snapshot_for_stage", return_value=None
        ) as refresh:
            result = _background(worktree, _client(worktree, per_role=True), reviewers)

        assert len(reviewers.stdins) > 1
        assert all(_role_of(stdin) for stdin in reviewers.stdins)
        assert all(CW_POSTS_RULE in stdin for stdin in reviewers.stdins)
        assert refresh.call_args.kwargs["courier"] is not None
        assert len(entries_for("test", producer="codex-verdict")) == 1
        assert result.posted_comment_ids == []

    @pytest.mark.parametrize("per_role", [True, False, None])
    def test_an_engine_lane_ignores_the_key(
        self, worktree: Path, caplog: pytest.LogCaptureFixture, per_role: bool | None
    ) -> None:
        task = _seed(worktree)
        client = _client(worktree, per_role=per_role)
        posts = TurnLog()
        with caplog.at_level(logging.INFO):
            chosen = session_round_for(
                client, task, engine_configured=True, posts=posts
            )

        assert chosen == SessionRound(client, task, posts)
        assert chosen.posts is posts
        assert "codex review round mode=engine" in caplog.text


class TestTicketRead:
    def test_off_github_only_session_turns_run(self, worktree: Path) -> None:
        reviewers = _Reviewers()
        client = _client(worktree, tracker="linear", operator_ids=("operator",))

        result = _background(worktree, client, reviewers)

        assert result.status == "stage_complete"
        assert len(reviewers.runner.calls) == 1
        assert _PM in prompt_roles(reviewers.stdins[0])

    def test_on_github_the_refresh_still_runs(self, worktree: Path) -> None:
        with patch(
            "cw.ticket_snapshot._binding.snapshot_for_stage", return_value=None
        ) as refresh:
            _background(worktree, _client(worktree), _Reviewers())

        # Once for the role files, once for the comments the turn recorded.
        assert refresh.call_count == 2

    def test_an_unreadable_ticket_stops_the_stage(self, worktree: Path) -> None:
        def _reply(_argv: list[str], stdin: str | None) -> CodexRunResult:
            content = turn_output(
                prompt_sha(stdin), [], ticket_read_error="linear get_issue: 401"
            )
            return CodexRunResult(0, "", "", output_file_content=content)

        reviewers = _Reviewers()
        reviewers.runner = ScriptedCodexRunner().add(is_session_turn, _reply)

        result = _background(worktree, _client(worktree), reviewers)

        assert result.blocker is not None
        assert result.blocker.reason == "plan_missing_context"
        assert "linear get_issue: 401" in result.blocker.details

    @pytest.mark.parametrize("stored", [True, False])
    def test_a_turn_that_submits_nothing_is_recorded_not_blocked(
        self, worktree: Path, stored: bool, caplog: pytest.LogCaptureFixture
    ) -> None:
        updates: dict[str, object] = {}
        if stored:
            old = datetime(2026, 1, 1, tzinfo=UTC)
            snapshot = _resolutions(
                "operator", client="test", ticket_id="T-1", fetched_at=old
            )
            updates["snapshot_digest"] = write_snapshot(snapshot)
            updates["snapshot_fetched_at"] = old
        reviewers = _Reviewers(
            {_CODE: session_doc(_CODE, _finding())}, {}, fix={"new.py": _FIXED}
        )
        client = _client(
            worktree, tracker="linear", operator_ids=("operator",), fix_loop=True
        )

        result = _background(worktree, client, reviewers, **updates)

        assert result.status == "stage_complete"
        assert result.friction_highlights.count(SNAPSHOT_NOT_REFRESHED) == 1
        assert "codex review ticket snapshot not refreshed" in caplog.text
        degraded = _degraded()
        expected = (
            ("refresh_failed", "turn_failed")
            if stored
            else ("read_untrusted", "missing")
        )
        assert degraded == [expected] * 2
        assert ("widget_registry" in reviewers.fix_stdins[0]) is stored

    def test_a_submission_makes_the_round_fresh(self, worktree: Path) -> None:
        def _submit() -> None:
            append_pending(
                worktree,
                client="test",
                ticket_id="T-1",
                session_id="sess-1",
                document=StdinDocument(title="Title", body="Body"),
            )

        client = _client(worktree, tracker="linear", operator_ids=("operator",))

        result = _background(worktree, client, _Reviewers(on_turn=_submit))

        assert SNAPSHOT_NOT_REFRESHED not in result.friction_highlights
        assert _degraded() == []


class TestRefreshedSince:
    """The freshness check itself, over a stand-in row and snapshot."""

    _TASK = TicketTask(ticket_id="T-1", client="test", stage=Stage.REVIEW)
    _SINCE = datetime(2026, 1, 1, 12, 0, 5, 900_000, tzinfo=UTC)

    def test_no_row_is_not_fresh(self) -> None:
        assert not refreshed_since(self._TASK, self._SINCE, stage="review")
        assert _degraded() == []

    @pytest.mark.parametrize(
        ("second", "fresh"), [(5, True), (4, False), (None, False)]
    )
    def test_the_fetch_is_compared_in_whole_seconds(
        self, monkeypatch: pytest.MonkeyPatch, second: int | None, fresh: bool
    ) -> None:
        row = self._TASK.model_copy(update={"snapshot_digest": "d"})
        read = (
            None
            if second is None
            else _resolutions(
                fetched_at=datetime(2026, 1, 1, 12, 0, second, tzinfo=UTC)
            )
        )
        monkeypatch.setattr("cw.ticket_snapshot._refresh._row_of", lambda _task: row)
        monkeypatch.setattr(
            "cw.ticket_snapshot._refresh._read_or_degrade",
            lambda _row, **_kwargs: read,
        )

        assert refreshed_since(self._TASK, self._SINCE, stage="review") is fresh


def _degraded() -> list[tuple[object, object]]:
    events = read_events(event_types=[OrchestratorEventType.TICKET_SNAPSHOT_DEGRADED])
    return [(e.payload["kind"], e.payload["reason"]) for e in events]


class TestPosting:
    def test_cw_enqueues_no_codex_verdict(
        self, worktree: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO):
            _background(worktree, _client(worktree), _Reviewers())

        assert entries_for("test", producer="codex-verdict") == []
        assert (worktree / REVIEW_VERDICT_COMMENT_RELATIVE_PATH).exists()
        assert (worktree / REVIEW_VERDICT_JSON_RELATIVE_PATH).exists()
        assert "codex review verdict not posted by cw" in caplog.text

    def test_an_unparseable_park_enqueues_nothing(self, worktree: Path) -> None:
        reviewers = _Reviewers()
        reviewers.runner = ScriptedCodexRunner().add(
            is_session_turn, CodexRunResult(0, "", "", output_file_content="prose")
        )

        result = _background(worktree, _client(worktree), reviewers)

        assert result.blocker is not None
        assert result.blocker.reason == "codex_review_unparseable"
        assert (worktree / REVIEW_UNPARSEABLE_ARTIFACT_RELATIVE_PATH).exists()
        assert entries_for("test", producer="codex-verdict") == []

    def test_a_one_turn_claude_confirm_is_not_enqueued(self, worktree: Path) -> None:
        """The confirm session posted its own findings (#4702)."""
        client = _client(worktree, review=ReviewConfig(convergence="clean"))
        claude = SessionClaudeRunner(
            {_CODE: session_doc(_CODE, _finding())}, posted=("IC_confirm",)
        )

        with patch("cw.codex_background.RealClaudeRunner", lambda: claude):
            result = _background(worktree, client, _Reviewers())

        assert result.blocker is not None
        assert result.blocker.reason == "codex_must_fix_findings"
        assert len(claude.stdins) == 1
        assert entries_for("test", producer="codex-verdict") == []
        text = (worktree / REVIEW_VERDICT_COMMENT_RELATIVE_PATH).read_text()
        assert "Claude Review Verdict" in text
        assert result.posted_comment_ids == ["IC_1", "IC_confirm"]

    def test_a_resumed_one_turn_confirm_is_not_enqueued(self, worktree: Path) -> None:
        client = _client(
            worktree,
            tracker="linear",
            operator_ids=("operator",),
            review=ReviewConfig(convergence="clean"),
        )
        down = SessionClaudeRunner(raw_result=ClaudeRunResult(1, "", "overloaded"))
        with patch("cw.codex_background.RealClaudeRunner", lambda: down):
            first = _background(worktree, client, _Reviewers())
        assert first.blocker is not None
        assert first.blocker.reason == "confirm_backend_unavailable"
        task = load_dev_queue().tasks[0]
        reviewers = _Reviewers()
        claude = SessionClaudeRunner({_CODE: session_doc(_CODE, _finding())})

        with patch("cw.codex_background.RealClaudeRunner", lambda: claude):
            outcome = _review_and_confirm(
                runner=reviewers.runner,
                task=task,
                worktree=worktree,
                client=client,
                wall_clock_budget_seconds=None,
                deadline=None,
                sid="sess-2",
                config_model=None,
                config_reasoning_effort=None,
                posts=TurnLog(),
            )

        assert reviewers.runner.calls == []  # no loop round, no courier turn
        assert len(claude.stdins) == 1
        assert outcome.reviewer_label == "Claude"
        assert outcome.cw_posts is False

    def test_off_github_the_confirm_runs_no_courier_turn(self, worktree: Path) -> None:
        reviewers = _Reviewers()
        client = _client(
            worktree,
            tracker="linear",
            operator_ids=("operator",),
            review=ReviewConfig(convergence="clean"),
        )
        claude = SessionClaudeRunner()

        with patch("cw.codex_background.RealClaudeRunner", lambda: claude):
            result = _background(worktree, client, reviewers)

        assert result.status == "stage_complete"
        assert len(claude.stdins) == 1
        assert len(reviewers.runner.calls) == 1

    def test_a_per_role_claude_verdict_is_still_enqueued(self, worktree: Path) -> None:
        client = _client(
            worktree, per_role=True, review=ReviewConfig(convergence="clean")
        )

        with patch("cw.codex_background.RealClaudeRunner", _claude_must_fix):
            result = _background(worktree, client, _Reviewers())

        assert result.blocker is not None
        assert result.blocker.reason == "codex_must_fix_findings"
        (entry,) = entries_for("test", producer="codex-verdict")
        assert "Claude Review Verdict" in entry.parts[0]


class TestPostedIds:
    def _run(
        self, worktree: Path, *rounds: _Docs, fix_loop: bool = False, **kwargs: Any
    ) -> AutoDevResult:
        reviewers = _Reviewers(
            *rounds, posted=("IC_7",), post_failure="second part refused", **kwargs
        )
        return _background(worktree, _client(worktree, fix_loop=fix_loop), reviewers)

    def _assert_reported(self, result: AutoDevResult) -> None:
        assert result.posted_comment_ids == ["IC_7"]
        assert result.post_failure_reason == "second part refused"

    def test_a_clean_round(self, worktree: Path) -> None:
        result = self._run(worktree)

        assert result.status == "stage_complete"
        self._assert_reported(result)

    @pytest.mark.parametrize("fix_loop", [False, True], ids=["park", "fix-cap"])
    def test_a_must_fix_park(self, worktree: Path, fix_loop: bool) -> None:
        docs = {_CODE: session_doc(_CODE, _finding())}

        result = self._run(worktree, docs, fix_loop=fix_loop)

        assert result.blocker is not None
        assert result.blocker.reason == "codex_must_fix_findings"
        self._assert_reported(result)

    def test_an_unpushed_head_park(self, worktree: Path) -> None:
        commit_tracked_file(worktree, "late.py")
        with patch(
            "cw.codex_background.push_and_verify_head",
            side_effect=subprocess.CalledProcessError(1, "git push"),
        ):
            result = self._run(worktree, fix_loop=True)

        assert result.blocker is not None
        assert result.blocker.reason == "codex_unpushed_at_exit"
        self._assert_reported(result)

    def test_a_later_cycle_failure(self, worktree: Path) -> None:
        reviewers = _Reviewers(
            {_CODE: session_doc(_CODE, _finding())},
            fix={"new.py": _FIXED},
            posted=("IC_7",),
            post_failure="second part refused",
        )
        runner = ScriptedCodexRunner().add(is_session_turn, reviewers._session, times=1)
        runner.add(is_session_turn, CodexRunResult(1, "", "boom"))
        runner.add(
            lambda argv, _stdin: _is_fix_argv(argv),
            WritingReply({"new.py": _FIXED}, _FIX_NOOP),
        )
        reviewers.runner = runner

        result = _background(worktree, _client(worktree, fix_loop=True), reviewers)

        assert result.status == "blocked"
        self._assert_reported(result)

    def test_an_unexpected_error(self, worktree: Path) -> None:
        with patch(
            "cw.codex_background.stamp_stage_facts", side_effect=RuntimeError("boom")
        ):
            result = self._run(worktree)

        assert result.blocker is not None
        assert result.blocker.reason == "unexpected_error"
        self._assert_reported(result)
