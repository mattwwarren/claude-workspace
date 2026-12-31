"""``cw review confirm`` as one review session per round (#4702).

The default mode of a lane: one ``codex exec`` turn (per shard) or one
``claude -p`` call reads the ticket, runs every reviewer as a subagent and posts
its own findings comment. The per-role mode is ``tests/test_cli_review_confirm.py``.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import pytest

from cw.claude_review import ClaudeRunResult, build_claude_review_argv
from cw.cli import main
from cw.codex_review import _prepare_review_pass
from cw.codex_review._session_prompt import FINDINGS_PATH
from cw.codex_review._session_round import SessionRoundDocument
from cw.codex_runner import CodexRunResult
from cw.config import get_client
from cw.dev_queue import load_dev_queue
from cw.dev_queue.storage import save_dev_queue
from cw.models import QueueItemStatus, Stage
from cw.review_convergence import LEDGER_RELATIVE_PATH
from tests._claude_review_helpers import (
    error_envelope,
    review_envelope,
    truncated_envelope,
)
from tests._codex_review_helpers import (
    _SHARD_FILES,
    _doc_json,
    _finding_payload,
    _ok_result,
    _shard_limit_inputs,
    _stem_content,
    exclude_cw_dir,
)
from tests._review_confirm_harness import (
    Harness,
    github_tracked,
    make_harness,
    round_snapshots,
)
from tests._review_convergence_helpers import (
    fresh_ledger,
    live_merge_base,
    write_ledger,
)
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.codex_limit_streams import usage_limit_result
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.outbox_builders import entries_for
from tests._shared.session_round import (
    SessionClaudeRunner,
    answer_session_turn,
    prompt_roles,
    session_doc,
)
from tests._shared.session_seeding import _make_ticket_task

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from click.testing import Result

    from cw.models import DevQueueStore, TicketTask

_CLIENT = "acme"
_TICKET = "T-4702"
_SESSION = "sess-abc"
_UNAVAILABLE = 3
_ROUND_FAILED = 4
_CODE = "Code Quality Reviewer"
_TODAYS_KEYS = [
    "available",
    "backend",
    "reviewed_sha",
    "result_blocker_reason",
    "verdict",
]
_POST_KEYS = ["posted_comment_ids", "post_failure_reason"]
_FAILED_KEYS = ["available", "backend", "round_failed", "cause", "detail"]
_ACCESS = (
    "codex_review_per_role: true",
    "subagents",
    "network access",
    "reading and commenting on the ticket",
    "a writable temporary directory",
    "if the client sets bindings.tickets, its mcp map also needs an entry",
    "for the confirm harness (codex or claude-native)",
    "A client with no bindings.tickets block needs no entry",
)

needs_codex = pytest.mark.binary_on_path("codex")


@pytest.fixture
def make(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Harness]:
    def _make(**kwargs: Any) -> Harness:
        harness = make_harness(
            tmp_path,
            make_git_repo_with_origin,
            monkeypatch,
            ticket=_TICKET,
            client=_CLIENT,
            session=_SESSION,
            **kwargs,
        )
        exclude_cw_dir(harness.repo)
        return harness

    return _make


@pytest.fixture
def harness(make: Callable[..., Harness]) -> Harness:
    return make()


def _payload(result: Result) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(result.stdout)
    return payload


def _failed(result: Result, cause: str) -> str:
    """The detail of an exit-4 *cause*."""
    assert result.exit_code == _ROUND_FAILED, result.output
    payload = _payload(result)
    assert payload["available"] is True
    assert payload["round_failed"] is True
    assert payload["cause"] == cause
    return str(payload["detail"])


def _must_fix() -> dict[str, object]:
    return _finding_payload(
        severity="MUST_FIX",
        file="feature.py",
        line_start=1,
        line_end=1,
        evidence="x = 1",
    )


def _all_failed(harness: Harness) -> dict[str, dict[str, Any]]:
    return {
        role: session_doc(role, status="failed", detail="could not read its file")
        for role in _session_roles(harness)
    }


def _session_roles(harness: Harness) -> list[str]:
    """The one-session roster: the per-role one plus the ticket's own reviewer."""
    return [*harness.roles, "Product Manager Reviewer"]


def _rows() -> list[TicketTask]:
    return [t for t in load_dev_queue().tasks if t.ticket_id == _TICKET]


def _ids(row: TicketTask) -> list[str]:
    return [claim.comment_id for claim in row.posted_comments]


def _shardable(harness: Harness) -> None:
    """Commit four files and patch a limit every file fits but the diff does not."""
    for relpath in _SHARD_FILES:
        commit_tracked_file(harness.repo, relpath, _stem_content(relpath))
    prepared = _prepare_review_pass(
        harness.task, harness.repo, "main", config_branch="main", session_round=True
    )
    overhead, costs = _shard_limit_inputs(prepared)
    limit = overhead + 2 * max(costs.values())
    harness.monkeypatch.setattr("cw.codex_review.CODEX_MAX_PROMPT_CHARS", limit)


def _stray(repo: Path) -> None:
    (repo / "stray.py").write_text("stray = 1\n", encoding="utf-8")


def _claude(
    harness: Harness, runner: SessionClaudeRunner, *extra: str
) -> tuple[Result, SessionClaudeRunner]:
    harness.patch_session_claude(runner)
    return harness.cli.invoke(main, harness.args("--backend", "claude", *extra)), runner


@needs_codex
class TestCodexRound:
    def test_one_session_turn_reviews_every_role(self, harness: Harness) -> None:
        result, runner = harness.invoke_session(answer_session_turn())

        assert result.exit_code == 0, result.output
        (call,) = runner.calls
        files = prompt_roles(call["stdin"])
        assert set(harness.roles) <= set(files)
        assert all((harness.repo / path).is_file() for path in files.values())
        assert (harness.repo / FINDINGS_PATH).is_file()
        payload = _payload(result)
        assert list(payload) == [*_TODAYS_KEYS, *_POST_KEYS]
        assert payload["reviewed_sha"] == harness.head()
        assert payload["result_blocker_reason"] is None
        assert payload["posted_comment_ids"] == ["IC_1"]
        assert payload["post_failure_reason"] is None

    def test_no_courier_and_no_stored_snapshot_needed(self, harness: Harness) -> None:
        _write_tracker_config(get_client(_CLIENT).workspace_path, "linear")
        assert _rows()[0].snapshot_digest is None

        def _refuse(*_args: object) -> object:
            msg = "a one-session round starts no courier"
            raise AssertionError(msg)

        harness.monkeypatch.setattr("cw.tracker_io.courier_refresher", _refuse)

        result, runner = harness.invoke_session(answer_session_turn())

        assert result.exit_code == 0, result.output
        assert len(runner.calls) == 1

    def test_github_refreshes_the_snapshot_without_a_courier(
        self, harness: Harness
    ) -> None:
        asked = github_tracked(harness)
        calls = harness.spy_run_review()

        result, _runner = harness.invoke_session(answer_session_turn())

        assert result.exit_code == 0, result.output
        assert asked
        assert round_snapshots(calls[0]).github is True

    def test_unreadable_ticket_exits_4_plan_missing_context(
        self, harness: Harness
    ) -> None:
        reply = answer_session_turn(ticket_read_error="gh issue view: 401", posted=())

        result, _runner = harness.invoke_session(reply)

        detail = _failed(result, "plan_missing_context")
        assert "gh issue view: 401" in detail
        assert all(words in detail for words in _ACCESS)
        assert list(_payload(result)) == _FAILED_KEYS
        assert _ids(_rows()[0]) == []

    def test_unreadable_ticket_outranks_a_must_fix_document(
        self, harness: Harness
    ) -> None:
        reply = answer_session_turn(
            {_CODE: session_doc(_CODE, _must_fix())}, ticket_read_error="gh: 401"
        )

        result, _runner = harness.invoke_session(reply)

        assert "gh: 401" in _failed(result, "plan_missing_context")

    @pytest.mark.parametrize(
        "reply", [CodexRunResult(1, "", "boom"), usage_limit_result()]
    )
    def test_backend_down_exits_3(
        self, harness: Harness, reply: CodexRunResult
    ) -> None:
        result, _runner = harness.invoke_session(reply)

        assert result.exit_code == _UNAVAILABLE, result.output
        assert _payload(result)["cause"] == "backend_error"

    def test_timeout_exits_4(self, harness: Harness) -> None:
        reply = CodexRunResult(-1, "", "", timed_out=True)

        result, _runner = harness.invoke_session(reply)

        assert "codex_timeout" in _failed(result, "reviewers_failed")

    def test_every_reviewer_reporting_failed_exits_4_not_3(
        self, harness: Harness
    ) -> None:
        result, runner = harness.invoke_session(
            answer_session_turn(_all_failed(harness))
        )

        assert set(prompt_roles(runner.calls[0]["stdin"])) == set(
            _session_roles(harness)
        )
        _failed(result, "reviewers_failed")

    def test_missing_role_document_exits_4_partial(self, harness: Harness) -> None:
        result, _runner = harness.invoke_session(answer_session_turn({_CODE: None}))

        assert _CODE in _failed(result, "partial")

    def test_a_must_fix_is_a_verdict(self, harness: Harness) -> None:
        reply = answer_session_turn({_CODE: session_doc(_CODE, _must_fix())})

        result, _runner = harness.invoke_session(reply)

        assert result.exit_code == 0, result.output
        assert _payload(result)["result_blocker_reason"] == "codex_must_fix_findings"

    def test_a_crash_exits_3(self, harness: Harness) -> None:
        def _reply(_argv: list[str], _stdin: str | None) -> CodexRunResult:
            msg = "no such device"
            raise OSError(msg)

        result, _runner = harness.invoke_session(_reply)

        assert result.exit_code == _UNAVAILABLE, result.output
        assert _payload(result)["cause"] == "crash"

    def test_a_session_write_exits_4_worktree_mutated(self, harness: Harness) -> None:
        def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
            _stray(harness.repo)
            return answer_session_turn()(argv, stdin)

        result, _runner = harness.invoke_session(_reply)

        _failed(result, "worktree_mutated")
        assert _ids(_rows()[0]) == ["IC_1"]

    def test_sharded_confirm_runs_one_turn_per_shard(self, harness: Harness) -> None:
        _shardable(harness)

        result, runner = harness.invoke_session(answer_session_turn())

        assert result.exit_code == 0, result.output
        shards = _payload(result)["verdict"]["shards"]
        assert len(shards) > 1
        assert len(runner.calls) == len(shards)


@needs_codex
class TestPosts:
    def test_reported_ids_land_on_the_row_and_sibling_rows(
        self, harness: Harness
    ) -> None:
        store = load_dev_queue()
        store.tasks.append(
            _make_ticket_task(
                ticket_id=_TICKET,
                client=_CLIENT,
                stage=Stage.FINALIZE,
                status=QueueItemStatus.COMPLETED,
            )
        )
        save_dev_queue(store)
        before = [(row.status, row.stage) for row in _rows()]

        result, _runner = harness.invoke_session(answer_session_turn(posted=("IC_7",)))

        assert result.exit_code == 0, result.output
        assert [_ids(row) for row in _rows()] == [["IC_7"], ["IC_7"]]
        assert [(row.status, row.stage) for row in _rows()] == before

    def test_post_failure_is_reported_and_logged_with_exit_0(
        self, harness: Harness, caplog: pytest.LogCaptureFixture
    ) -> None:
        reply = answer_session_turn(posted=(), post_failure="gh: 403")

        with caplog.at_level(logging.WARNING):
            result, _runner = harness.invoke_session(reply)

        assert result.exit_code == 0, result.output
        payload = _payload(result)
        assert payload["posted_comment_ids"] == []
        assert "gh: 403" in payload["post_failure_reason"]
        assert "reported a failed post ticket_id=T-4702" in caplog.text

    def test_ids_are_recorded_when_the_round_exits_4(self, harness: Harness) -> None:
        reply = answer_session_turn({_CODE: None}, posted=("IC_7",))

        result, _runner = harness.invoke_session(reply)

        _failed(result, "partial")
        assert list(_payload(result)) == _FAILED_KEYS
        assert _ids(_rows()[0]) == ["IC_7"]

    @pytest.mark.parametrize(
        ("docs", "exit_code"), [({}, 0), ({_CODE: None}, _ROUND_FAILED)]
    )
    def test_a_failing_row_save_leaves_the_exit_code_unchanged(
        self,
        harness: Harness,
        caplog: pytest.LogCaptureFixture,
        docs: dict[str, None],
        exit_code: int,
    ) -> None:
        def _save(store: DevQueueStore) -> None:
            if any(row.posted_comments for row in store.tasks):
                msg = "disk full"
                raise OSError(msg)
            save_dev_queue(store)

        harness.monkeypatch.setattr("cw.dev_queue.storage.save_dev_queue", _save)

        with caplog.at_level(logging.WARNING):
            result, _runner = harness.invoke_session(
                answer_session_turn(docs, posted=("IC_7",))
            )

        assert result.exit_code == exit_code, result.output
        (warning,) = [
            r.getMessage() for r in caplog.records if r.name == "cw.posted_comments"
        ]
        assert "IC_7" in warning
        if exit_code == 0:
            payload = _payload(result)
            assert payload["verdict"]["reviewed_sha"] == harness.head()
            assert "IC_7" in payload["post_failure_reason"]
            assert "OSError: disk full" in payload["post_failure_reason"]

    def test_cw_posts_and_enqueues_nothing(self, harness: Harness) -> None:
        result, _runner = harness.invoke_session(answer_session_turn())

        assert result.exit_code == 0, result.output
        assert entries_for(_CLIENT) == []


class TestClaudeRound:
    @pytest.mark.parametrize(
        ("extra", "model"), [((), None), (("--model", "opus"), "opus")]
    )
    def test_one_claude_call_with_the_wrapper_schema(
        self, harness: Harness, extra: tuple[str, ...], model: str | None
    ) -> None:
        result, runner = _claude(harness, SessionClaudeRunner(), *extra)

        assert result.exit_code == 0, result.output
        schema = json.dumps(SessionRoundDocument.model_json_schema())
        assert runner.argvs == [build_claude_review_argv(model=model, schema=schema)]
        assert runner.timeouts == [None]
        assert "## Claude reviewer findings" in runner.stdins[0]
        assert set(harness.roles) <= set(prompt_roles(runner.stdins[0]))
        payload = _payload(result)
        assert list(payload) == [*_TODAYS_KEYS, *_POST_KEYS]
        assert payload["backend"] == "claude"

    @pytest.mark.parametrize(
        "raw",
        [
            ClaudeRunResult(1, "", "boom"),
            ClaudeRunResult(127, "", "claude: command not found"),
            ClaudeRunResult(0, error_envelope(), ""),
        ],
        ids=["nonzero", "spawn-error", "error-envelope"],
    )
    def test_claude_backend_down_exits_3(
        self, harness: Harness, raw: ClaudeRunResult
    ) -> None:
        result, _runner = _claude(harness, SessionClaudeRunner(raw_result=raw))

        assert result.exit_code == _UNAVAILABLE, result.output
        assert _payload(result)["cause"] == "backend_error"

    @pytest.mark.parametrize(
        "options",
        [
            {"raw_result": ClaudeRunResult(-1, "", "", timed_out=True)},
            {"raw_result": ClaudeRunResult(0, "", "")},
            {"raw_result": ClaudeRunResult(0, truncated_envelope(), "")},
            {"sha": "b" * 40},
        ],
        ids=["timeout", "empty", "truncated", "other-sha"],
    )
    def test_claude_content_failures_exit_4(
        self, harness: Harness, options: dict[str, Any]
    ) -> None:
        result, _runner = _claude(harness, SessionClaudeRunner(**options))

        detail = _failed(result, "reviewers_failed")
        assert detail.startswith("backend=claude; ")

    def test_claude_reviewers_all_failed_exit_4(self, harness: Harness) -> None:
        runner = SessionClaudeRunner(_all_failed(harness))

        result, _runner = _claude(harness, runner)

        _failed(result, "reviewers_failed")

    def test_claude_unreadable_ticket_exits_4(self, harness: Harness) -> None:
        runner = SessionClaudeRunner(
            {_CODE: session_doc(_CODE, _must_fix())},
            ticket_read_error="linear get_issue: 401",
            posted=(),
        )

        result, _runner = _claude(harness, runner)

        detail = _failed(result, "plan_missing_context")
        assert detail.startswith("backend=claude; ")
        assert "linear get_issue: 401" in detail
        assert all(words in detail for words in _ACCESS)
        assert _ids(_rows()[0]) == []

    def test_claude_ids_recorded(self, harness: Harness) -> None:
        result, _runner = _claude(harness, SessionClaudeRunner(posted=("IC_7",)))

        assert _payload(result)["posted_comment_ids"] == ["IC_7"]
        assert _ids(_rows()[0]) == ["IC_7"]

    def test_claude_write_exits_4_with_recovery_refs(self, harness: Harness) -> None:
        runner = SessionClaudeRunner(posted=("IC_7",), side_effect=_stray)

        result, _runner = _claude(harness, runner)

        detail = _failed(result, "worktree_mutated")
        assert "role=claude-review-session" in detail
        (ref,) = _payload(result)["recovery_refs"]
        assert git_in(harness.repo, "rev-parse", "--verify", ref)
        assert not (harness.repo / "stray.py").exists()
        assert _ids(_rows()[0]) == ["IC_7"]


class TestModeSelection:
    @needs_codex
    def test_per_role_lane_runs_one_codex_call_per_role_and_records_nothing(
        self, make: Callable[..., Harness]
    ) -> None:
        harness = make(per_role=True)

        result, runner = harness.invoke(harness.all_roles(_ok_result()))

        assert result.exit_code == 0, result.output
        assert len(runner.calls) == len(harness.roles)
        assert list(_payload(result)) == _TODAYS_KEYS
        assert _ids(_rows()[0]) == []

    def test_per_role_lane_runs_one_claude_call_per_role_and_records_nothing(
        self, make: Callable[..., Harness]
    ) -> None:
        harness = make(per_role=True)
        answer = ClaudeRunResult(0, review_envelope(_doc_json()), "")

        result, runner = harness.invoke_claude([answer] * len(harness.roles))

        assert result.exit_code == 0, result.output
        assert len(runner.calls) == len(harness.roles)
        assert list(_payload(result)) == _TODAYS_KEYS
        assert _ids(_rows()[0]) == []

    @needs_codex
    def test_engine_client_keeps_the_per_role_path(
        self, make: Callable[..., Harness]
    ) -> None:
        review = {"convergence": "clean", "engine": {"skill": "repo-review"}}
        harness = make(client_extra={"review": review})

        result, runner = harness.invoke(harness.all_roles(_ok_result()))

        assert result.exit_code == 0, result.output
        assert len(runner.calls) == len(harness.roles)
        assert list(_payload(result)) == _TODAYS_KEYS


@needs_codex
def test_a_failed_round_leaves_the_ledger_alone(harness: Harness) -> None:
    ledger = fresh_ledger(ticket_id=_TICKET, fork_point=live_merge_base(harness.repo))
    write_ledger(
        harness.repo,
        ledger.model_copy(update={"diff_base": live_merge_base(harness.repo)}),
    )
    before = (harness.repo / LEDGER_RELATIVE_PATH).read_bytes()

    result, _runner = harness.invoke_session(
        answer_session_turn(ticket_read_error="gh: 401")
    )

    _failed(result, "plan_missing_context")
    assert (harness.repo / LEDGER_RELATIVE_PATH).read_bytes() == before


@needs_codex
def test_a_crash_in_a_later_shard_keeps_the_earlier_ids(harness: Harness) -> None:
    """The ids of a finished shard were posted, whatever stopped the next one."""
    _shardable(harness)
    turns: list[int] = []

    def _reply(argv: list[str], stdin: str | None) -> CodexRunResult:
        turns.append(1)
        if len(turns) > 1:
            msg = "no such device"
            raise OSError(msg)
        return answer_session_turn(posted=("IC_7",))(argv, stdin)

    result, _runner = harness.invoke_session(_reply)

    assert result.exit_code == _UNAVAILABLE, result.output
    assert _payload(result)["cause"] == "crash"
    assert _ids(_rows()[0]) == ["IC_7"]
