"""Tests for ``cw review confirm``: the independent codex confirmation round (#2787).

The command wraps ``cw.codex_review.run_review`` for the converge-to-clean
review mode and speaks a small exit-code contract the prose obeys (R19, R26,
R29): 0 is a verdict (never a clean signal by itself), 3 means the backend is
down and nothing else does, 4 means the round failed on a healthy backend,
2 is Click's usage error, and 1 is a ``CwError`` or an uncaught exception.

The codex reviewer is a system we do not own, so every runner result is built
from the existing success builders (``_ok_result``) or the captured
``capacity_turn_failed`` codex stream, never a hand-authored codex payload.
The one exception is the prompt-size rejection stream (#2864), whose message
is quoted from the ticket on that capture's event shape until a real capture
exists.
``codex`` itself is never spawned: the autouse ``_hide_optional_binaries``
fixture hides it, ``@needs_codex`` makes it appear present for a deterministic
``/usr/bin/codex``, and a ``_SequencedRunner`` is injected in place of
``RealCodexRunner``.
"""

from __future__ import annotations

import dataclasses
import inspect
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import click
import pytest
from click.testing import CliRunner

from cw import codex_review
from cw._git import git_output
from cw.claude_review import ClaudeReviewRound, ClaudeRunResult, FakeClaudeRunner
from cw.cli import main
from cw.cli.review import confirm as confirm_cli
from cw.codex_review import (
    CODEX_BUDGET_EXHAUSTED,
    CODEX_MAX_PROMPT_CHARS,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_REVIEW_WORKTREE_MUTATED,
    CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS,
    _prepare_review_pass,
    make_codex_blocked,
)
from cw.codex_review._shard import ReviewInputTooLargeError, plan_prompt_shards
from cw.codex_runner import CodexRunResult
from cw.dev_queue import load_dev_queue
from cw.events import read_events
from cw.exceptions import CwError
from cw.models.enums import OrchestratorEventType
from cw.models.orchestrator_config.stage import StageExecutorConfig
from cw.read_only_guard import READ_ONLY_ROLE_WROTE, take_snapshot
from cw.review_convergence import (
    LEDGER_RELATIVE_PATH,
    ResolutionSpec,
    load_ledger,
)
from cw.review_findings import ReviewVerdict
from cw.ticket_snapshot import SnapshotContext, context_for_client, read_for_stage
from tests._claude_review_helpers import (
    error_envelope,
    review_envelope,
    truncated_envelope,
)
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._codex_review_helpers import (
    _SHARD_FILES,
    _doc_json,
    _finding_payload,
    _ok_result,
    _prompt_files,
    _SequencedRunner,
    _shard_limit_inputs,
    _stem_content,
)
from tests._review_confirm_harness import (
    Harness,
    github_tracked,
    make_harness,
    round_snapshots,
    tolerate_paths,
)
from tests._review_convergence_helpers import (
    MergedMainBranch,
    branch_that_merged_main,
    codex_audit_fixture,
    consolidated_verdict,
    ledger_with_rounds,
    live_merge_base,
    merge_origin_commit,
    publish_develop,
    rewind_origin_main,
    side_branch_commit,
    structurally_invalid_doc_json,
    write_ledger,
)
from tests._shared.codex_limit_streams import usage_limit_result
from tests._shared.git_repos import commit_tracked_file, dirty_tracked_file, git_in

if TYPE_CHECKING:
    from collections.abc import Callable

    from click.testing import Result

    from cw.auto_dev_result import AutoDevResult
    from cw.codex_review import _ReviewPassInputs
    from cw.codex_review._shard import _ShardPlan
    from cw.review_findings import CapturedDiff

    type _CapturedDiff = tuple[CapturedDiff, str, list[str]]

_CLIENT = "acme"
_TICKET = "T-2787"
_SESSION = "sess-abc"
_CAPACITY_FIXTURE = "capacity_turn_failed.jsonl"
#: Hand-authored from the ticket's quoted wording (#2864); see the fixture header.
_INPUT_TOO_LARGE_FIXTURE = "input_too_large_turn_failed.jsonl"
_REJECTED_SIZES = {"actual_chars": 1379349, "max_chars": 1048576}
_UNAVAILABLE = 3
_ROUND_FAILED = 4
_STOP = "stop here"
_ROW_BASE = "epic/x"  # distinct from the client default ("main")

#: Makes ``codex`` look present on PATH (a deterministic ``/usr/bin/codex``).
needs_codex = pytest.mark.binary_on_path("codex")


def _installed_capture_diff() -> Callable[[Path, str], _CapturedDiff]:
    """What the review pass calls to capture its diff right now.

    Read from the module's namespace, where the confirm's diff-base adapter puts
    its own, so an installed adapter is what comes back.
    """
    from cw.codex_review._context import core as review_context

    installed: Callable[[Path, str], _CapturedDiff] = review_context.__dict__[
        "_capture_diff"
    ]
    return installed


def _capacity() -> CodexRunResult:
    """A non-zero backend exit: the captured codex stream ending in ``turn.failed``."""
    return CodexRunResult(
        returncode=1, stdout=codex_audit_fixture(_CAPACITY_FIXTURE), stderr=""
    )


def _input_too_large() -> CodexRunResult:
    """A prompt-size rejection (#2864): the ticket's message on the capture's shape."""
    return CodexRunResult(
        returncode=1, stdout=codex_audit_fixture(_INPUT_TOO_LARGE_FIXTURE), stderr=""
    )


def _input_too_large_without_sizes() -> CodexRunResult:
    """The same rejection with the sizes stripped from its message."""
    stream = codex_audit_fixture(_INPUT_TOO_LARGE_FIXTURE).replace(
        ": actual_chars 1379349 > max_chars 1048576", ""
    )
    assert "actual_chars" not in stream
    return CodexRunResult(returncode=1, stdout=stream, stderr="")


def _unparseable() -> CodexRunResult:
    """A clean exit whose output file is not a document."""
    return dataclasses.replace(_ok_result(), output_file_content="not json")


def _discarding(severity: str) -> CodexRunResult:
    """A clean exit whose document cannot be built while claiming one finding."""
    return CodexRunResult(
        returncode=0,
        stdout="",
        stderr="",
        output_file_content=structurally_invalid_doc_json(severity),
    )


def _must_fix_result() -> CodexRunResult:
    """A document carrying a MUST_FIX anchored in the harness diff (``feature.py``)."""
    return _ok_result(
        findings=[
            _finding_payload(
                severity="MUST_FIX",
                file="feature.py",
                line_start=1,
                line_end=1,
                evidence="x = 1",
            )
        ]
    )


@pytest.fixture
def harness(
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> Harness:
    return make_harness(
        tmp_path,
        make_git_repo_with_origin,
        monkeypatch,
        ticket=_TICKET,
        client=_CLIENT,
        session=_SESSION,
        per_role=True,
    )


def _payload(result: Result) -> dict[str, object]:
    payload: dict[str, object] = json.loads(result.stdout)
    return payload


# ---------------------------------------------------------------------------
# Large-diff setup (#2864): extra files and a limit derived from the pass
# ---------------------------------------------------------------------------

_HUGE_FILE = "huge/blob.py"


def _shard_must_fix(path: str) -> CodexRunResult:
    """A document carrying a MUST_FIX anchored on line 1 of *path*."""
    stem = Path(path).stem
    return _ok_result(
        findings=[
            _finding_payload(
                severity="MUST_FIX",
                file=path,
                line_start=1,
                line_end=1,
                evidence=f"{stem}_0 = 0",
            )
        ]
    )


def _prepared_after_commits(h: Harness) -> _ReviewPassInputs:
    """The pass ``confirm`` will build, taken AFTER the extra files landed."""
    return _prepare_review_pass(
        h.task,
        h.repo,
        "main",
        config_branch="main",
    )


class _ShardSetup(NamedTuple):
    prepared: _ReviewPassInputs
    limit: int
    plans: list[_ShardPlan]

    def calls(self) -> int:
        return len(self.prepared.roles) * len(self.plans)

    def results(self, **at: CodexRunResult) -> list[CodexRunResult]:
        """One ok result per role per shard; *at* overrides ``s<shard>r<role>``."""
        return [
            at.get(f"s{shard}r{role}", _ok_result())
            for shard in range(1, len(self.plans) + 1)
            for role in range(len(self.prepared.roles))
        ]


def _shardable(h: Harness) -> _ShardSetup:
    """Commit four files and patch a limit every file fits but the diff does not."""
    for relpath in _SHARD_FILES:
        commit_tracked_file(h.repo, relpath, _stem_content(relpath))
    prepared = _prepared_after_commits(h)
    overhead, costs = _shard_limit_inputs(prepared)
    limit = overhead + 2 * max(costs.values())
    assert max(len(p) for p in prepared.prompts_by_role.values()) > limit
    assert limit >= overhead + max(costs.values())
    plans = plan_prompt_shards(prepared, limit)
    assert len(plans) > 1
    h.monkeypatch.setattr("cw.codex_review.CODEX_MAX_PROMPT_CHARS", limit)
    return _ShardSetup(prepared, limit, plans)


def _oversize_file_limit(h: Harness) -> int:
    """Commit one file too large for any prompt and patch the limit to match."""
    for relpath in _SHARD_FILES:
        commit_tracked_file(h.repo, relpath, _stem_content(relpath))
    commit_tracked_file(h.repo, _HUGE_FILE, _stem_content(_HUGE_FILE, 400))
    overhead, costs = _shard_limit_inputs(_prepared_after_commits(h))
    small = max(cost for path, cost in costs.items() if path != _HUGE_FILE)
    limit = overhead + small + 1
    assert costs[_HUGE_FILE] > limit - overhead
    h.monkeypatch.setattr("cw.codex_review.CODEX_MAX_PROMPT_CHARS", limit)
    return limit


def _verdict_shards(result: Result) -> list[dict[str, object]]:
    verdict = _payload(result)["verdict"]
    assert isinstance(verdict, dict)
    shards = verdict["shards"]
    assert isinstance(shards, list)
    return shards


def _detail(result: Result) -> str:
    detail = _payload(result)["detail"]
    assert isinstance(detail, str)
    return detail


def _assert_unavailable(
    result: Result, cause: str, backend: str = "codex"
) -> dict[str, object]:
    assert result.exit_code == _UNAVAILABLE, result.output
    payload = _payload(result)
    assert payload["available"] is False
    assert payload["backend"] == backend
    assert payload["cause"] == cause
    assert "detail" in payload
    return payload


def _assert_round_failed(
    result: Result, cause: str, backend: str = "codex"
) -> dict[str, object]:
    assert result.exit_code == _ROUND_FAILED, result.output
    payload = _payload(result)
    assert payload["available"] is True
    assert payload["backend"] == backend
    assert payload["round_failed"] is True
    assert payload["cause"] == cause
    assert "verdict" not in payload
    return payload


def _assert_not_outage(result: Result) -> None:
    """Exit is not 3 and stdout never claims ``available: false``."""
    assert result.exit_code != _UNAVAILABLE
    if result.stdout.strip():
        assert _payload(result).get("available") is not False


# ---------------------------------------------------------------------------
# Exit-code contract (R19, R26, R29), asserted as a table
# ---------------------------------------------------------------------------


def _raise(exc: BaseException) -> Callable[..., object]:
    def _boom(**_kwargs: object) -> object:
        raise exc

    return _boom


def _scn_ok(h: Harness) -> Result:
    return h.invoke(h.all_roles(_ok_result()))[0]


def _scn_binary_missing(h: Harness) -> Result:
    h.monkeypatch.setattr("shutil.which", lambda *_a, **_k: None)
    return h.invoke(h.all_roles(_ok_result()))[0]


def _scn_crash(h: Harness) -> Result:
    h.monkeypatch.setattr("cw.codex_review.run_review", _raise(OSError("boom")))
    return h.invoke(h.all_roles(_ok_result()))[0]


def _scn_backend_error(h: Harness) -> Result:
    return h.invoke(h.all_roles(_capacity()))[0]


def _scn_partial(h: Harness) -> Result:
    return h.invoke(h.results(_ok_result(), rest=_capacity()))[0]


def _scn_usage_limit(h: Harness) -> Result:
    """#4171: every role hit the codex usage limit, a backend outage."""
    return h.invoke(h.all_roles(usage_limit_result()))[0]


def _scn_reviewers_failed(h: Harness) -> Result:
    return h.invoke(h.all_roles(_unparseable()))[0]


def _scn_discarded(h: Harness) -> Result:
    return h.invoke(h.results(_discarding("SHOULD_FIX"), rest=_ok_result()))[0]


def _scn_input_too_large(h: Harness) -> Result:
    return h.invoke(h.all_roles(_input_too_large()))[0]


def _scn_file_too_large(h: Harness) -> Result:
    _oversize_file_limit(h)
    return h.invoke([])[0]


def _scn_usage_error(h: Harness) -> Result:
    return h.cli.invoke(main, ["review", "confirm", "--ticket-id", _TICKET])


def _scn_unknown_ticket(h: Harness) -> Result:
    args = h.args()
    args[args.index(_TICKET)] = "T-9999"
    return h.cli.invoke(main, args)


_EXIT_TABLE: dict[str, tuple[Callable[[Harness], Result], int]] = {
    "verdict": (_scn_ok, 0),
    "binary_missing": (_scn_binary_missing, 3),
    "crash": (_scn_crash, 3),
    "backend_error": (_scn_backend_error, 3),
    "usage_limit": (_scn_usage_limit, 3),
    "partial": (_scn_partial, 4),
    "reviewers_failed": (_scn_reviewers_failed, 4),
    "discarded_findings": (_scn_discarded, 4),
    "input_too_large": (_scn_input_too_large, 4),
    "file_too_large": (_scn_file_too_large, 4),
    "usage_error": (_scn_usage_error, 2),
    "cw_error": (_scn_unknown_ticket, 1),
}


@needs_codex
@pytest.mark.parametrize("scenario", list(_EXIT_TABLE))
def test_exit_code_table(harness: Harness, scenario: str) -> None:
    scenario_fn, expected = _EXIT_TABLE[scenario]

    result = scenario_fn(harness)

    assert result.exit_code == expected, result.output
    # Only exit 3 prints available:false; exit 0 and exit 4 print available:true.
    availability = {3: False, 0: True, 4: True}
    if expected in availability:
        assert _payload(result)["available"] is availability[expected]
    else:
        _assert_not_outage(result)


# ---------------------------------------------------------------------------
# Backend down: exit 3, the only uncharged class
# ---------------------------------------------------------------------------


def test_codex_binary_absent_is_binary_missing(harness: Harness) -> None:
    # No @needs_codex: the autouse fixture hides codex, exactly as on a CI host.
    runner = _SequencedRunner([])
    harness.monkeypatch.setattr("cw.codex_runner.RealCodexRunner", lambda: runner)

    result = harness.cli.invoke(main, harness.args())

    payload = _assert_unavailable(result, "binary_missing")
    assert "codex" in str(payload["detail"])
    assert runner.calls == []


@needs_codex
@pytest.mark.parametrize("exc", [OSError("no such device"), CwError("cw broke")])
def test_run_review_oserror_or_cwerror_is_crash(
    harness: Harness, exc: Exception
) -> None:
    harness.monkeypatch.setattr("cw.codex_review.run_review", _raise(exc))

    result, _runner = harness.invoke([])

    payload = _assert_unavailable(result, "crash")
    assert str(exc) in str(payload["detail"])
    assert type(exc).__name__ in str(payload["detail"])


@needs_codex
def test_nonzero_backend_exit_for_every_role_is_backend_error(
    harness: Harness,
) -> None:
    result, runner = harness.invoke(harness.all_roles(_capacity()))

    payload = _assert_unavailable(result, "backend_error")
    assert len(runner.calls) == len(harness.roles)
    for role in harness.roles:
        assert f"{role} (codex_model_capacity)" in str(payload["detail"])


# ---------------------------------------------------------------------------
# Round failed on a healthy backend: exit 4, never exit 3 (R26)
# ---------------------------------------------------------------------------


@needs_codex
def test_partial_round_is_exit_four_with_the_per_role_detail(harness: Harness) -> None:
    result, _runner = harness.invoke(harness.results(_ok_result(), rest=_capacity()))

    _assert_round_failed(result, "partial")
    for role in harness.roles[1:]:
        assert f"{role} (codex_model_capacity)" in _detail(result)


@needs_codex
def test_all_unparseable_is_reviewers_failed(harness: Harness) -> None:
    result, _runner = harness.invoke(harness.all_roles(_unparseable()))

    _assert_round_failed(result, "reviewers_failed")
    for role in harness.roles:
        assert f"{role} ({CODEX_REVIEW_UNPARSEABLE})" in _detail(result)


@needs_codex
def test_mixed_nonzero_and_unparseable_is_reviewers_failed(harness: Harness) -> None:
    result, _runner = harness.invoke(harness.results(_capacity(), rest=_unparseable()))

    _assert_round_failed(result, "reviewers_failed")
    assert f"{harness.roles[0]} (codex_model_capacity)" in _detail(result)


@needs_codex
def test_failures_matching_neither_class_are_reviewers_failed(
    harness: Harness,
) -> None:
    """A zero-document run whose reasons are not backend-side is not an outage."""
    result, _runner = harness.invoke(
        harness.all_roles(
            CodexRunResult(returncode=-1, stdout="", stderr="", timed_out=True)
        )
    )

    _assert_round_failed(result, "reviewers_failed")
    assert "codex_timeout" in _detail(result)


def _dirty_untracked(repo: Path) -> None:
    (repo / "stray.txt").write_text("a reviewer wrote this\n", encoding="utf-8")


def _move_head(repo: Path) -> None:
    (repo / "tracked.py").write_text("y = 2\n", encoding="utf-8")
    git_in(repo, "add", "tracked.py")
    git_in(repo, "commit", "-m", "reviewer commit")


def _edit_artifact(repo: Path) -> None:
    """Rewrite an ignored plan file: no git state changes, only the artifact."""
    (repo / ".cw").mkdir(exist_ok=True)
    (repo / ".cw" / ".gitignore").write_text("*\n", encoding="utf-8")
    (repo / ".cw" / "plan.md").write_text("# rewritten\n", encoding="utf-8")


@needs_codex
@pytest.mark.parametrize("mutate", [_dirty_untracked, _move_head, _edit_artifact])
def test_worktree_changed_across_the_call_is_worktree_mutated(
    harness: Harness, mutate: Callable[[Path], None]
) -> None:
    harness.spy_run_review(after=mutate)

    result, _runner = harness.invoke(harness.all_roles(_ok_result()))

    payload = _assert_round_failed(result, "worktree_mutated")
    assert "worktree" in str(payload["detail"])


@needs_codex
@pytest.mark.parametrize("severity", ["SHOULD_FIX", "MUST_FIX"])
def test_discarded_findings_round_is_exit_four_never_zero_or_three(
    harness: Harness, severity: str
) -> None:
    queued = harness.results(_discarding(severity), rest=_ok_result())
    # Precondition on the REAL classification: the structurally invalid document
    # is a ReviewerRunFailure carrying the tally, and run_review blocks on it
    # ahead of the partial branch.
    outcome, verdict = codex_review.run_review(
        runner=_SequencedRunner(list(queued)),
        task=harness.task,
        worktree=harness.repo,
        default_branch="main",
        base_branch="main",
        model=None,
        reasoning_effort=None,
        wall_clock_budget_seconds=None,
        session_id="confirm-precondition",
        fix_loop_enabled=False,
    )
    assert outcome.blocker is not None
    assert outcome.blocker.reason == CODEX_REVIEWER_FAILURE_DISCARDED_FINDINGS
    assert verdict is not None
    [failure] = verdict.run_failures_with_should_fix_discards
    assert failure.role == harness.roles[0]
    assert failure.reason == CODEX_REVIEW_UNPARSEABLE
    assert failure.discarded_finding_severities == {severity: 1}

    result, _runner = harness.invoke(queued)

    _assert_round_failed(result, "discarded_findings")
    detail = _detail(result)
    assert harness.roles[0] in detail
    assert CODEX_REVIEW_UNPARSEABLE in detail
    assert severity in detail


@needs_codex
def test_nit_only_discard_is_partial_not_discarded_findings(harness: Harness) -> None:
    """The discard gate is SHOULD_FIX and above: a NIT tally is an ordinary partial."""
    result, _runner = harness.invoke(
        harness.results(_discarding("NIT"), rest=_ok_result())
    )

    _assert_round_failed(result, "partial")


@needs_codex
def test_discarded_findings_round_is_not_recorded_clean_and_never_converges(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = harness.head()
    ledger = ledger_with_rounds(
        (),
        shas=[head],
        confirm="codex",
        ticket_id=_TICKET,
        fork_point="main",
        diff_base=live_merge_base(harness.repo),
    )
    assert ledger.status == "awaiting_confirm"
    ledger_path = write_ledger(harness.repo, ledger)
    before = ledger_path.read_bytes()

    result, _runner = harness.invoke(
        harness.results(_discarding("SHOULD_FIX"), rest=_ok_result())
    )

    _assert_round_failed(result, "discarded_findings")
    assert ledger_path.read_bytes() == before
    monkeypatch.chdir(harness.repo)
    status = harness.cli.invoke(
        main, ["review", "converge", "status", "--ledger", str(ledger_path)]
    )
    assert status.exit_code == 0, status.output
    summary = json.loads(status.stdout)
    assert summary["status"] == "awaiting_confirm"
    assert summary["next_action"] == "confirm"
    assert summary["awaiting_confirm_sha"] == head
    assert not summary.get("last_clean_sha")
    finalize = harness.cli.invoke(
        main, ["review", "converge", "finalize", "--ledger", str(ledger_path)]
    )
    assert finalize.exit_code == 1, finalize.output
    assert json.loads(finalize.stdout)["decision"] == "confirm_required"
    assert "sentinel" not in finalize.stdout.lower()
    assert list(harness.repo.rglob("round-*-verdict.json")) == []
    assert ledger_path.read_bytes() == before


# ---------------------------------------------------------------------------
# Not an outage (each exits with a code other than 3)
# ---------------------------------------------------------------------------


@needs_codex
@pytest.mark.parametrize(
    "args",
    [
        ["--client", _CLIENT],
        ["--ticket-id", _TICKET],
        ["--ticket-id", _TICKET, "-c", _CLIENT, "--no-such-option"],
    ],
    ids=["missing-ticket-id", "missing-client", "unknown-option"],
)
def test_usage_errors_exit_two_with_nothing_on_stdout(
    harness: Harness, args: list[str]
) -> None:
    result = harness.cli.invoke(main, ["review", "confirm", *args])

    assert result.exit_code == 2
    assert result.stdout == ""
    _assert_not_outage(result)


@needs_codex
def test_unknown_ticket_is_a_cwerror_before_run_review(harness: Harness) -> None:
    calls = harness.spy_run_review()
    args = harness.args()
    args[args.index(_TICKET)] = "T-9999"

    result = harness.cli.invoke(main, args)

    assert result.exit_code == 1
    assert calls == []
    _assert_not_outage(result)


@needs_codex
def test_unresolvable_client_is_a_cwerror_before_run_review(harness: Harness) -> None:
    calls = harness.spy_run_review()
    args = harness.args()
    args[args.index(_CLIENT)] = "no-such-client"

    result = harness.cli.invoke(main, args)

    assert result.exit_code == 1
    assert calls == []
    _assert_not_outage(result)


@needs_codex
def test_unreadable_worktree_is_a_cwerror_not_an_outage(
    harness: Harness, tmp_path: Path
) -> None:
    not_a_repo = tmp_path / "plain-dir"
    not_a_repo.mkdir()
    calls = harness.spy_run_review()

    result = harness.cli.invoke(main, [*harness.args(), "--worktree", str(not_a_repo)])

    assert result.exit_code == 1
    assert calls == []
    _assert_not_outage(result)


@needs_codex
def test_worktree_of_another_ticket_is_refused_before_run_review(
    harness: Harness,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    other_repo, _origin = make_git_repo_with_origin("wt-other-ticket")
    calls = harness.spy_run_review()

    result = harness.cli.invoke(main, [*harness.args(), "--worktree", str(other_repo)])

    assert result.exit_code == 1
    assert "does not belong to ticket" in result.output
    assert calls == []
    _assert_not_outage(result)


@needs_codex
def test_unresolvable_ticket_worktree_is_refused_before_run_review(
    harness: Harness,
) -> None:
    calls = harness.spy_run_review()
    harness.monkeypatch.setattr(
        "cw.cli.review.confirm.resolve_task_worktree", lambda *_a, **_k: None
    )

    result = harness.cli.invoke(main, harness.args())

    assert result.exit_code == 1
    assert "Cannot resolve the worktree" in result.output
    assert calls == []
    _assert_not_outage(result)


@needs_codex
def test_unexpected_exception_outside_the_try_exits_one(harness: Harness) -> None:
    def _broken_runner() -> object:
        msg = "runner constructor exploded"
        raise RuntimeError(msg)

    harness.monkeypatch.setattr("cw.codex_runner.RealCodexRunner", _broken_runner)

    result = harness.cli.invoke(main, harness.args())

    assert result.exit_code == 1
    assert isinstance(result.exception, RuntimeError)
    _assert_not_outage(result)


@needs_codex
def test_unexpected_exception_inside_run_review_is_not_swallowed(
    harness: Harness,
) -> None:
    """Only OSError and CwError are crash; anything else fails closed as exit 1."""
    harness.monkeypatch.setattr(
        "cw.codex_review.run_review", _raise(RuntimeError("logic bug"))
    )

    result, _runner = harness.invoke([])

    assert result.exit_code == 1
    assert isinstance(result.exception, RuntimeError)
    _assert_not_outage(result)


# ---------------------------------------------------------------------------
# Exit 0: a verdict, never a clean signal by itself
# ---------------------------------------------------------------------------


@needs_codex
def test_dirty_plus_partial_is_exit_zero_with_the_must_fix_verdict(
    harness: Harness,
) -> None:
    """The block_reason branch wins over the partial branch, so this is exit 0."""
    result, _runner = harness.invoke(
        harness.results(_must_fix_result(), rest=_capacity())
    )

    assert result.exit_code == 0, result.output
    payload = _payload(result)
    assert payload["available"] is True
    assert payload["result_blocker_reason"] == "codex_must_fix_findings"
    verdict = ReviewVerdict.model_validate(payload["verdict"])
    assert verdict.blocking is True
    assert [af.finding.severity for af in verdict.accepted] == ["MUST_FIX"]
    assert "round_failed" not in payload
    assert "cause" not in payload


@needs_codex
def test_partial_without_the_finding_is_exit_four(harness: Harness) -> None:
    """The control: the same roster without the MUST_FIX is a failed round."""
    result, _runner = harness.invoke(harness.results(_ok_result(), rest=_capacity()))

    _assert_round_failed(result, "partial")


@needs_codex
def test_happy_path_prints_the_verdict_envelope(harness: Harness) -> None:
    result, runner = harness.invoke(harness.all_roles(_ok_result()))

    assert result.exit_code == 0, result.output
    payload = _payload(result)
    assert payload["available"] is True
    assert payload["backend"] == "codex"
    assert payload["reviewed_sha"] == harness.head()
    assert payload["result_blocker_reason"] is None
    verdict = ReviewVerdict.model_validate(payload["verdict"])
    assert verdict.reviewed_sha == harness.head()
    assert verdict.blocking is False
    assert len(runner.calls) == len(harness.roles)


@needs_codex
def test_the_exit_zero_verdict_is_accepted_by_converge_suppress(
    harness: Harness,
) -> None:
    result, _runner = harness.invoke(harness.all_roles(_ok_result()))
    assert result.exit_code == 0, result.output
    ledger_path = write_ledger(
        harness.repo,
        ledger_with_rounds(
            (),
            shas=[harness.head()],
            ticket_id=_TICKET,
            diff_base=live_merge_base(harness.repo),
        ),
    )

    suppressed = harness.cli.invoke(
        main,
        ["review", "converge", "suppress", "-", "--ledger", str(ledger_path)],
        input=json.dumps({"verdict": _payload(result)["verdict"]}),
    )

    assert suppressed.exit_code == 0, suppressed.output
    output = json.loads(suppressed.stdout)
    assert output["suppressed"] == 0
    assert output["verdict"] == _payload(result)["verdict"]


# ---------------------------------------------------------------------------
# Arguments handed to run_review
# ---------------------------------------------------------------------------


@needs_codex
def test_arguments_to_run_review(harness: Harness) -> None:
    calls = harness.spy_run_review()

    result, runner = harness.invoke(harness.all_roles(_ok_result()))

    assert result.exit_code == 0, result.output
    [kwargs] = calls
    assert kwargs["runner"] is runner
    assert kwargs["task"] == harness.task
    assert kwargs["worktree"] == harness.repo
    assert kwargs["default_branch"] == "main"
    assert kwargs["model"] is None
    assert kwargs["reasoning_effort"] == "high"
    assert kwargs["session_id"] == f"confirm-{_SESSION}"
    assert kwargs["wall_clock_budget_seconds"] is None
    assert kwargs["fix_loop_enabled"] is False
    # The codex prompt limit, so a diff over it is sharded (#2864).
    assert kwargs["max_prompt_chars"] == CODEX_MAX_PROMPT_CHARS
    # Left at run_review's own defaults rather than passed.
    assert "claim_tier_enabled" not in kwargs
    assert "disposition_drift_check_enabled" not in kwargs
    # cw imposes no deadline on any role (R20).
    assert all(call["timeout"] is None for call in runner.calls)


# ---------------------------------------------------------------------------
# Prompt-size rejections and sharding (#2864)
# ---------------------------------------------------------------------------


@needs_codex
def test_every_role_rejected_for_size_is_input_too_large_not_an_outage(
    harness: Harness,
) -> None:
    result, runner = harness.invoke(harness.all_roles(_input_too_large()))

    payload = _assert_round_failed(result, "input_too_large")
    _assert_not_outage(result)
    assert payload["actual_chars"] == _REJECTED_SIZES["actual_chars"]
    assert payload["max_chars"] == _REJECTED_SIZES["max_chars"]
    assert "file" not in payload
    assert "actual_chars=1379349 max_chars=1048576" in str(payload["detail"])
    assert len(runner.calls) == len(harness.roles)


@needs_codex
def test_a_size_rejection_without_sizes_omits_the_size_keys(
    harness: Harness,
) -> None:
    result, _runner = harness.invoke(
        harness.all_roles(_input_too_large_without_sizes())
    )

    payload = _assert_round_failed(result, "input_too_large")
    assert "actual_chars" not in payload
    assert "max_chars" not in payload
    assert list(payload) == [
        "available",
        "backend",
        "round_failed",
        "cause",
        "detail",
    ]


@needs_codex
def test_one_role_rejected_for_size_is_input_too_large_not_partial(
    harness: Harness,
) -> None:
    result, _runner = harness.invoke(
        harness.results(_input_too_large(), rest=_ok_result())
    )

    payload = _assert_round_failed(result, "input_too_large")
    assert payload["actual_chars"] == _REJECTED_SIZES["actual_chars"]


@needs_codex
def test_a_large_diff_is_reviewed_in_shards_and_prints_their_coverage(
    harness: Harness,
) -> None:
    setup = _shardable(harness)

    result, runner = harness.invoke(setup.results())

    assert result.exit_code == 0, result.output
    assert _payload(result)["result_blocker_reason"] is None
    assert len(runner.calls) == setup.calls()
    assert all(len(str(call["stdin"])) <= setup.limit for call in runner.calls)
    seen = {path for call in runner.calls for path in _prompt_files(call["stdin"])}
    assert seen == set(setup.prepared.changed_files)
    shards = _verdict_shards(result)
    assert [s["index"] for s in shards] == list(range(1, len(setup.plans) + 1))
    assert all(s["reviewed"] is True for s in shards)


@needs_codex
def test_a_must_fix_in_the_second_shard_is_a_must_fix_round(
    harness: Harness,
) -> None:
    setup = _shardable(harness)
    target = setup.plans[1].files[0]

    result, _runner = harness.invoke(setup.results(s2r0=_shard_must_fix(target)))

    assert result.exit_code == 0, result.output
    assert _payload(result)["result_blocker_reason"] == "codex_must_fix_findings"


@needs_codex
def test_a_role_failure_in_shard_two_beside_a_must_fix_is_an_unreviewed_shard(
    harness: Harness,
) -> None:
    setup = _shardable(harness)
    target = setup.plans[0].files[0]

    result, _runner = harness.invoke(
        setup.results(s1r0=_shard_must_fix(target), s2r0=_capacity())
    )

    assert result.exit_code == 0, result.output
    assert _payload(result)["result_blocker_reason"] == "codex_must_fix_findings"
    shards = _verdict_shards(result)
    assert shards[1]["reviewed"] is False
    assert shards[0]["reviewed"] is True


@needs_codex
def test_a_size_rejection_in_one_shard_beside_a_must_fix_stays_a_verdict(
    harness: Harness,
) -> None:
    """Review Note 1: the MUST_FIX block reason wins; the shard is unreviewed."""
    setup = _shardable(harness)
    target = setup.plans[1].files[0]

    result, _runner = harness.invoke(
        setup.results(s1r0=_input_too_large(), s2r0=_shard_must_fix(target))
    )

    assert result.exit_code == 0, result.output
    assert _payload(result)["result_blocker_reason"] == "codex_must_fix_findings"
    assert _verdict_shards(result)[0]["reviewed"] is False


@needs_codex
def test_a_sharded_size_rejection_keeps_its_sizes_after_the_shard(
    harness: Harness,
) -> None:
    setup = _shardable(harness)

    result, _runner = harness.invoke(setup.results(s1r0=_input_too_large()))

    payload = _assert_round_failed(result, "input_too_large")
    total = len(setup.plans)
    assert (
        f"{setup.prepared.roles[0]} (codex_input_too_large) shard 1/{total}: "
        "actual_chars=1379349 max_chars=1048576"
    ) in str(payload["detail"])
    assert payload["actual_chars"] == _REJECTED_SIZES["actual_chars"]
    assert payload["max_chars"] == _REJECTED_SIZES["max_chars"]


@needs_codex
def test_one_file_over_the_limit_is_file_too_large_before_any_codex_call(
    harness: Harness,
) -> None:
    limit = _oversize_file_limit(harness)

    result, runner = harness.invoke([])

    payload = _assert_round_failed(result, "file_too_large")
    _assert_not_outage(result)
    assert payload["file"] == _HUGE_FILE
    assert payload["max_chars"] == limit
    actual = payload["actual_chars"]
    assert isinstance(actual, int)
    assert actual > limit
    assert payload["detail"] == (
        f"{_HUGE_FILE}: one changed file does not fit a review prompt: "
        f"actual_chars={actual} max_chars={limit}"
    )
    assert runner.calls == []


@needs_codex
def test_under_the_limit_the_prompts_and_json_keep_todays_shape(
    harness: Harness,
) -> None:
    prepared = _prepared_after_commits(harness)
    queued = harness.results(
        _discarding("SHOULD_FIX"), _must_fix_result(), rest=_ok_result()
    )

    result, runner = harness.invoke(queued)

    assert result.exit_code == 0, result.output
    assert [call["stdin"] for call in runner.calls] == [
        prepared.prompts_by_role[role] for role in prepared.roles
    ]
    verdict = _payload(result)["verdict"]
    assert isinstance(verdict, dict)
    assert verdict["shards"] == []
    discards = verdict["run_failures_with_should_fix_discards"]
    assert isinstance(discards, list)
    assert discards
    assert all(failure["detail"] == "" for failure in discards)


def test_claude_backend_passes_no_limit_and_never_shards(harness: Harness) -> None:
    for relpath in _SHARD_FILES:
        commit_tracked_file(harness.repo, relpath, _stem_content(relpath))
    harness.monkeypatch.setattr("cw.codex_review.CODEX_MAX_PROMPT_CHARS", 1)
    calls = harness.spy_claude_review()
    codex_calls = harness.spy_run_review()

    roles = _prepared_after_commits(harness).roles

    result, _runner = harness.invoke_claude([_claude_ok() for _role in roles])

    assert result.exit_code == 0, result.output
    [kwargs] = calls
    assert kwargs.get("max_prompt_chars") is None
    assert codex_calls == []
    assert _verdict_shards(result) == []


@needs_codex
def test_ledger_diff_base_is_diff_base_not_scope_branch(
    harness: Harness, tmp_path: Path
) -> None:
    """Divergent refs: scope branch ``develop``, diff base the develop pin.

    ``develop`` carries a commit ``main`` lacks, merged into the feature
    branch, so the merge-base with ``origin/develop`` differs from both the
    merge-base with ``origin/main`` and the ledger ``fork_point``. The round
    must diff from the develop pin and still hand ``run_review`` the real
    scope branch name.
    """
    publish_develop(harness.repo)
    fork_point = live_merge_base(harness.repo, "main")
    merge_origin_commit(
        harness.repo, tmp_path / "develop-clone", "develop", "dev-only.py"
    )
    develop_base = live_merge_base(harness.repo, "develop")
    assert develop_base != live_merge_base(harness.repo, "main")
    assert develop_base != fork_point
    write_ledger(
        harness.repo,
        ledger_with_rounds(
            (),
            shas=[harness.head()],
            confirm="codex",
            ticket_id=_TICKET,
            fork_point=fork_point,
            diff_base=develop_base,
        ),
    )
    bases = _capture_codex_base(harness)
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        _installed_capture_diff()(harness.repo, "develop")
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.codex_review.run_review", _stub)

    result, _runner = harness.invoke([], "--default-branch", "develop")

    assert result.exit_code == _UNAVAILABLE, result.output
    # The flag overrides the merge base only; review config stays on the trust root.
    assert seen[0]["base_branch"] == "develop"
    assert seen[0]["default_branch"] == "main"
    assert bases == [develop_base]


@needs_codex
def test_default_reasoning_effort_is_none_when_the_codex_default_is_unpinned(
    harness: Harness,
) -> None:
    class _Unpinned:
        reasoning_effort = None

    harness.monkeypatch.setattr("cw.cli.review.confirm.StageExecutorConfig", _Unpinned)
    calls = harness.spy_run_review()

    result, _runner = harness.invoke(harness.all_roles(_ok_result()))

    assert result.exit_code == 0, result.output
    assert calls[0]["reasoning_effort"] is None


def test_stage_executor_default_is_what_the_command_narrows() -> None:
    """Guards the premise: the default is the pinned codex default, high."""
    effort = StageExecutorConfig().reasoning_effort
    assert effort is not None
    assert effort.value == "high"


@needs_codex
def test_session_id_falls_back_to_the_ticket_id_without_a_session(
    harness: Harness,
) -> None:
    row = harness.task.model_copy(update={"session_id": None})
    harness.monkeypatch.setattr("cw.cli.review.confirm._find_ticket", lambda *_a: row)
    calls = harness.spy_run_review()

    result, _runner = harness.invoke(harness.all_roles(_ok_result()))

    assert result.exit_code == 0, result.output
    assert calls[0]["session_id"] == f"confirm-{_TICKET}"


@needs_codex
def test_explicit_options_are_passed_through(harness: Harness) -> None:
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.codex_review.run_review", _stub)

    result, _runner = harness.invoke(
        [],
        "--default-branch",
        "develop",
        "--model",
        "gpt-test",
        "--reasoning-effort",
        "low",
    )

    assert result.exit_code == _UNAVAILABLE
    [kwargs] = seen
    assert kwargs["base_branch"] == "develop"
    assert kwargs["default_branch"] == "main"
    assert kwargs["model"] == "gpt-test"
    assert kwargs["reasoning_effort"] == "low"


@needs_codex
def test_default_branch_comes_from_the_client_config(
    harness: Harness, tmp_path: Path
) -> None:
    write_clients_yaml(
        ClientSpec(_CLIENT, workspace_path=tmp_path / "ws", default_branch="trunk")
    )
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.codex_review.run_review", _stub)

    harness.invoke([])

    assert seen[0]["default_branch"] == "trunk"


def test_help_lists_no_budget_or_timeout_option() -> None:
    result = CliRunner().invoke(main, ["review", "confirm", "--help"])

    assert result.exit_code == 0
    lowered = result.output.lower()
    for option in ("--ticket-id", "--client", "--worktree", "--default-branch"):
        assert option in lowered
    assert "budget" not in lowered
    assert "--timeout" not in lowered
    assert "exit" in lowered


# ---------------------------------------------------------------------------
# Side-effect set
# ---------------------------------------------------------------------------


def _row_snapshot() -> dict[str, object]:
    [row] = [
        t
        for t in load_dev_queue().tasks
        if t.ticket_id == _TICKET and t.client == _CLIENT
    ]
    return {
        "status": row.status,
        "stage": row.stage,
        "session_id": row.session_id,
        "pending_fix_dispatch": row.pending_fix_dispatch,
        "finding_dispositions": dict(row.finding_dispositions),
    }


def _non_snapshot_events() -> list[object]:
    """Every event but the pass's own ``ticket.snapshot_degraded`` (#3712).

    The pass reads a snapshot, and a row without one records that as
    observability. It is not a session event, a post or a row change.
    """
    return [
        event
        for event in read_events()
        if event.type is not OrchestratorEventType.TICKET_SNAPSHOT_DEGRADED
    ]


@needs_codex
def test_confirm_leaves_the_row_alone_and_posts_nothing(harness: Harness) -> None:
    def _no_comment(*_args: object, **_kwargs: object) -> None:
        msg = "confirm must not post a tracker comment"
        raise AssertionError(msg)

    harness.monkeypatch.setattr("cw.gh.post_issue_comment", _no_comment)
    before = _row_snapshot()

    result, _runner = harness.invoke(harness.all_roles(_ok_result()))

    assert result.exit_code == 0, result.output
    assert _row_snapshot() == before
    assert _non_snapshot_events() == []


# ---------------------------------------------------------------------------
# --backend claude (#2791): the same contract on a claude -p reviewer
# ---------------------------------------------------------------------------


def _claude_ok() -> ClaudeRunResult:
    return ClaudeRunResult(returncode=0, stdout=review_envelope(_doc_json()), stderr="")


def _claude_error() -> ClaudeRunResult:
    return ClaudeRunResult(returncode=0, stdout=error_envelope(), stderr="")


def _claude_unparseable() -> ClaudeRunResult:
    return ClaudeRunResult(returncode=0, stdout=truncated_envelope(), stderr="")


def _claude_discarding() -> ClaudeRunResult:
    return ClaudeRunResult(
        returncode=0,
        stdout=review_envelope(structurally_invalid_doc_json("SHOULD_FIX")),
        stderr="",
    )


def _claude_results(
    h: Harness, *first: ClaudeRunResult, rest: ClaudeRunResult
) -> list[ClaudeRunResult]:
    return [*first, *([rest] * (len(h.roles) - len(first)))]


def _claude_round(result: AutoDevResult) -> Callable[..., ClaudeReviewRound]:
    def _stub(**_kwargs: object) -> ClaudeReviewRound:
        return ClaudeReviewRound(result, None, backend_down=False)

    return _stub


def _scn_claude_ok(h: Harness) -> Result:
    return h.invoke_claude(_claude_results(h, rest=_claude_ok()))[0]


def _scn_claude_binary_missing(h: Harness) -> Result:
    runner = FakeClaudeRunner()
    h.monkeypatch.setattr("cw.claude_review.RealClaudeRunner", lambda: runner)
    h.monkeypatch.setattr("cw.claude_review._which_claude", lambda: None)
    result = h.cli.invoke(main, h.args("--backend", "claude"))
    assert runner.calls == []
    return result


def _scn_claude_backend_error(h: Harness) -> Result:
    return h.invoke_claude(_claude_results(h, rest=_claude_error()))[0]


def _scn_claude_crash(h: Harness) -> Result:
    h.monkeypatch.setattr(
        "cw.claude_review.run_claude_review", _raise(CwError("cw broke"))
    )
    return h.invoke_claude([])[0]


def _scn_claude_partial(h: Harness) -> Result:
    return h.invoke_claude(_claude_results(h, _claude_ok(), rest=_claude_error()))[0]


def _scn_claude_reviewers_failed(h: Harness) -> Result:
    return h.invoke_claude(_claude_results(h, rest=_claude_unparseable()))[0]


def _scn_claude_discarded(h: Harness) -> Result:
    return h.invoke_claude(_claude_results(h, _claude_discarding(), rest=_claude_ok()))[
        0
    ]


def _scn_claude_unknown_backend(h: Harness) -> Result:
    return h.cli.invoke(main, h.args("--backend", "gemini"))


_CLAUDE_EXIT_TABLE: dict[str, tuple[Callable[[Harness], Result], int, str | None]] = {
    "verdict": (_scn_claude_ok, 0, None),
    "binary_missing": (_scn_claude_binary_missing, 3, "binary_missing"),
    "backend_error": (_scn_claude_backend_error, 3, "backend_error"),
    "crash": (_scn_claude_crash, 3, "crash"),
    "partial": (_scn_claude_partial, 4, "partial"),
    "reviewers_failed": (_scn_claude_reviewers_failed, 4, "reviewers_failed"),
    "discarded_findings": (_scn_claude_discarded, 4, "discarded_findings"),
    "unknown_backend": (_scn_claude_unknown_backend, 2, None),
}


@pytest.mark.parametrize("scenario", list(_CLAUDE_EXIT_TABLE))
def test_claude_exit_code_table(harness: Harness, scenario: str) -> None:
    scenario_fn, expected, cause = _CLAUDE_EXIT_TABLE[scenario]

    result = scenario_fn(harness)

    assert result.exit_code == expected, result.output
    if expected == _UNAVAILABLE:
        assert cause is not None
        _assert_unavailable(result, cause, backend="claude")
    elif expected == _ROUND_FAILED:
        assert cause is not None
        _assert_round_failed(result, cause, backend="claude")
    elif expected == 0:
        assert _payload(result)["backend"] == "claude"
    else:
        assert result.stdout == ""
        _assert_not_outage(result)


def test_claude_happy_path_prints_the_verdict_envelope(harness: Harness) -> None:
    result, runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output
    payload = _payload(result)
    assert payload["available"] is True
    assert payload["backend"] == "claude"
    assert payload["reviewed_sha"] == harness.head()
    assert payload["result_blocker_reason"] is None
    verdict = ReviewVerdict.model_validate(payload["verdict"])
    assert verdict.reviewed_sha == harness.head()
    assert len(runner.calls) == len(harness.roles)
    assert all(call["cwd"] == harness.repo for call in runner.calls)
    assert all(call["timeout"] is None for call in runner.calls)


def test_claude_backend_error_detail_names_the_backend(harness: Harness) -> None:
    result, _runner = harness.invoke_claude(
        _claude_results(harness, rest=_claude_error())
    )

    payload = _assert_unavailable(result, "backend_error", backend="claude")
    assert str(payload["detail"]).startswith("backend=claude; ")


@pytest.mark.parametrize("mutate", [_dirty_untracked, _move_head, _edit_artifact])
def test_claude_call_level_worktree_change_is_worktree_mutated(
    harness: Harness, mutate: Callable[[Path], None]
) -> None:
    harness.spy_claude_review(after=mutate)

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    payload = _assert_round_failed(result, "worktree_mutated", backend="claude")
    assert "worktree" in str(payload["detail"])


def test_claude_returned_mutation_blocker_is_worktree_mutated(
    harness: Harness,
) -> None:
    """A per-role G4 park maps to the same cause even with no call-level change."""
    blocked = make_codex_blocked(
        ticket_id=_TICKET,
        worktree=harness.repo,
        reason=CODEX_REVIEW_WORKTREE_MUTATED,
        retry_eligible=False,
        details="backend=claude; role=Code Quality Reviewer; HEAD a -> b",
    )
    harness.monkeypatch.setattr(
        "cw.claude_review.run_claude_review", _claude_round(blocked)
    )

    result, _runner = harness.invoke_claude([])

    payload = _assert_round_failed(result, "worktree_mutated", backend="claude")
    assert (
        payload["detail"] == "backend=claude; role=Code Quality Reviewer; HEAD a -> b"
    )


def test_claude_budget_exhaustion_is_a_round_failure_not_an_outage(
    harness: Harness,
) -> None:
    blocked = make_codex_blocked(
        ticket_id=_TICKET,
        worktree=harness.repo,
        reason=CODEX_REVIEW_UNPARSEABLE,
        retry_eligible=True,
        details=f"backend=claude; Code Quality Reviewer ({CODEX_BUDGET_EXHAUSTED})",
    )
    harness.monkeypatch.setattr(
        "cw.claude_review.run_claude_review", _claude_round(blocked)
    )

    result, _runner = harness.invoke_claude([])

    _assert_round_failed(result, "reviewers_failed", backend="claude")


def test_claude_arguments_and_the_ledger_diff_base(harness: Harness) -> None:
    diff_base = live_merge_base(harness.repo)
    write_ledger(
        harness.repo,
        ledger_with_rounds(
            (),
            shas=[harness.head()],
            confirm="claude",
            ticket_id=_TICKET,
            # The identity key only: never a diff base.
            fork_point="identity-only-fork",
            diff_base=diff_base,
        ),
    )
    calls = harness.spy_claude_review()

    result, runner = harness.invoke_claude(
        _claude_results(harness, rest=_claude_ok()),
        "--model",
        "claude-sonnet-5-5",
        "--reasoning-effort",
        "low",
    )

    assert result.exit_code == 0, result.output
    [kwargs] = calls
    assert kwargs["runner"] is runner
    assert kwargs["task"] == harness.task
    assert kwargs["worktree"] == harness.repo
    assert kwargs["default_branch"] == "main"
    assert kwargs["base_ref"] == diff_base
    assert kwargs["base_ref"] != "identity-only-fork"
    assert kwargs["model"] == "claude-sonnet-5-5"
    assert kwargs["wall_clock_budget_seconds"] is None
    assert kwargs["session_id"] == f"confirm-{_SESSION}"
    assert "reasoning_effort" not in kwargs
    argv = runner.calls[0]["argv"]
    assert isinstance(argv, list)
    assert argv[-2:] == ["--model", "claude-sonnet-5-5"]


def test_claude_without_a_ledger_diffs_from_the_configured_branch(
    harness: Harness,
) -> None:
    calls = harness.spy_claude_review()

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output
    assert calls[0]["base_ref"] == "main"


def test_claude_path_never_needs_codex(harness: Harness) -> None:
    """No @needs_codex here: codex is hidden, and the claude path still runs."""
    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output


def test_claude_leaves_the_row_alone_and_posts_nothing(harness: Harness) -> None:
    def _no_comment(*_args: object, **_kwargs: object) -> None:
        msg = "confirm must not post a tracker comment"
        raise AssertionError(msg)

    harness.monkeypatch.setattr("cw.gh.post_issue_comment", _no_comment)
    before = _row_snapshot()

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output
    assert _row_snapshot() == before
    assert _non_snapshot_events() == []


@needs_codex
def test_explicit_codex_backend_is_the_default_path(harness: Harness) -> None:
    calls = harness.spy_run_review()

    result, _runner = harness.invoke(
        harness.all_roles(_ok_result()), "--backend", "codex"
    )

    assert result.exit_code == 0, result.output
    assert _payload(result)["backend"] == "codex"
    assert len(calls) == 1


def test_help_lists_the_backend_option() -> None:
    result = CliRunner().invoke(main, ["review", "confirm", "--help"])

    assert result.exit_code == 0
    assert "--backend" in result.output
    flat = " ".join(result.output.split())
    assert "[codex|claude]" in flat
    assert "default: codex" in flat


# ---------------------------------------------------------------------------
# The pinned diff base (#2800): the loop and the confirm review the same diff
# ---------------------------------------------------------------------------


def _merge_main(harness: Harness, tmp_path: Path) -> MergedMainBranch:
    return branch_that_merged_main(harness.repo, tmp_path / "main-clone")


def _awaiting_ledger_path(
    harness: Harness, *, fork_point: str, diff_base: str | None
) -> Path:
    """An ``awaiting_confirm``-at-HEAD ledger for this ticket, on disk."""
    return write_ledger(
        harness.repo,
        ledger_with_rounds(
            (),
            shas=[harness.head()],
            confirm="codex",
            ticket_id=_TICKET,
            fork_point=fork_point,
            diff_base=diff_base,
        ),
    )


def _write_pre_change_ledger(harness: Harness, *, fork_point: str) -> Path:
    """The on-disk shape a cw before #2800 wrote: no ``diff_base`` key at all."""
    path = _awaiting_ledger_path(harness, fork_point=fork_point, diff_base=None)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("diff_base")
    path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    return path


def _raw_diff(repo: Path, spec: str) -> str:
    """``git diff --no-color <spec>``, unstripped, as ``_capture_diff`` reads it."""
    return git_output(["diff", "--no-color", spec], cwd=repo)


def _capture_codex_base(harness: Harness) -> list[str]:
    """Record the base the codex capture adapter hands the real ``_capture_diff``."""
    from cw.codex_review import _diff

    real = _diff._capture_diff
    bases: list[str] = []

    def _spy(worktree: Path, base: str) -> object:
        bases.append(base)
        return real(worktree, base)

    harness.monkeypatch.setattr("cw.codex_review._diff._capture_diff", _spy)
    return bases


def _snapshot(path: Path) -> tuple[bytes, dict[str, object]]:
    return path.read_bytes(), _row_snapshot()


def _assert_nothing_ran_or_changed(
    result: Result,
    calls: list[dict[str, object]],
    path: Path,
    before: tuple[bytes, dict[str, object]],
) -> None:
    assert result.exit_code == 1, result.output
    assert calls == []
    assert _snapshot(path) == before
    assert read_events() == []
    _assert_not_outage(result)


@needs_codex
def test_loop_and_confirm_capture_the_same_diff_after_main_was_merged(
    harness: Harness, tmp_path: Path
) -> None:
    """The #2800 headline: one base for the loop, the codex and the claude round."""
    merged = _merge_main(harness, tmp_path)
    _awaiting_ledger_path(harness, fork_point=merged.fork_point, diff_base=None)
    pinned = harness.cli.invoke(
        main,
        [
            "review",
            "converge",
            "diff-base",
            "--worktree",
            str(harness.repo),
            "--default-branch",
            "main",
        ],
    )
    assert pinned.exit_code == 0, pinned.output
    diff_base = json.loads(pinned.stdout)["diff_base"]
    loop_text = _raw_diff(harness.repo, f"{diff_base}...origin/feature")

    codex_texts: list[str] = []

    def _codex_stub(**_kwargs: object) -> object:
        captured, _sha, _files = _installed_capture_diff()(harness.repo, "main")
        codex_texts.append(captured.text)
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.codex_review.run_review", _codex_stub)
    codex_result, _runner = harness.invoke([])
    assert codex_result.exit_code == _UNAVAILABLE, codex_result.output

    claude_texts: list[str] = []

    def _claude_stub(**kwargs: object) -> object:
        from cw.codex_review._diff import _capture_diff

        base_ref = kwargs["base_ref"]
        assert isinstance(base_ref, str)
        claude_texts.append(_capture_diff(harness.repo, base_ref)[0].text)
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.claude_review.run_claude_review", _claude_stub)
    claude_result, _claude_runner = harness.invoke_claude([])
    assert claude_result.exit_code == _UNAVAILABLE, claude_result.output

    [codex_text] = codex_texts
    [claude_text] = claude_texts
    assert loop_text == codex_text == claude_text
    assert loop_text == _raw_diff(harness.repo, "origin/main...HEAD")
    assert merged.main_only_file not in loop_text
    assert loop_text != _raw_diff(harness.repo, f"{merged.fork_point}...HEAD")


def _not_a_commit(harness: Harness, _merged: MergedMainBranch) -> str:
    assert harness.head()
    return "not-a-commit"


def _not_an_ancestor(harness: Harness, _merged: MergedMainBranch) -> str:
    return side_branch_commit(harness.repo)


def _stale_fork_point(_harness: Harness, merged: MergedMainBranch) -> str:
    return merged.fork_point


def _origin_main_gone(harness: Harness, merged: MergedMainBranch) -> str:
    git_in(harness.repo, "update-ref", "-d", "refs/remotes/origin/main")
    return merged.merge_base


_BAD_PINS: dict[str, tuple[Callable[[Harness, MergedMainBranch], str], str]] = {
    "not_a_commit": (_not_a_commit, "is not a commit"),
    "not_an_ancestor": (_not_an_ancestor, "is not an ancestor of HEAD"),
    "stale": (_stale_fork_point, "is stale"),
    "origin_unresolvable": (_origin_main_gone, "git merge-base origin/main HEAD"),
}


@needs_codex
@pytest.mark.parametrize("case", list(_BAD_PINS))
def test_an_unverifiable_pin_fails_closed_before_any_reviewer(
    harness: Harness, tmp_path: Path, case: str
) -> None:
    merged = _merge_main(harness, tmp_path)
    make_pin, message = _BAD_PINS[case]
    path = _awaiting_ledger_path(
        harness, fork_point=merged.fork_point, diff_base=make_pin(harness, merged)
    )
    before = _snapshot(path)
    calls = harness.spy_run_review()

    result, runner = harness.invoke(harness.all_roles(_ok_result()))

    _assert_nothing_ran_or_changed(result, calls, path, before)
    assert runner.calls == []
    assert message in result.stderr


@needs_codex
@pytest.mark.parametrize("backend", ["codex", "claude"])
def test_a_pre_change_ledger_is_back_filled_and_recorded(
    harness: Harness, tmp_path: Path, backend: str
) -> None:
    """Operator decision (b): a ledger the old cw wrote is pinned, not refused."""
    merged = _merge_main(harness, tmp_path)
    path = _write_pre_change_ledger(harness, fork_point=merged.fork_point)
    before = load_ledger(path)
    assert before is not None
    assert before.diff_base is None
    # The local tracking ref predates the push, so only a fetch finds the base.
    rewind_origin_main(harness.repo, merged.fork_point)

    if backend == "codex":
        bases = _capture_codex_base(harness)
        result, _runner = harness.invoke(harness.all_roles(_ok_result()))
    else:
        calls = harness.spy_claude_review()
        result, _claude = harness.invoke_claude(
            _claude_results(harness, rest=_claude_ok())
        )
        bases = [str(call["base_ref"]) for call in calls]

    assert result.exit_code == 0, result.output
    assert bases == [merged.merge_base]
    assert merged.merge_base == live_merge_base(harness.repo)
    after = load_ledger(path)
    assert after is not None
    assert after.diff_base == merged.merge_base
    assert after.model_dump(exclude={"diff_base"}) == before.model_dump(
        exclude={"diff_base"}
    )


def _remove_origin(harness: Harness) -> tuple[str, ...]:
    git_in(harness.repo, "remote", "remove", "origin")
    return ()


def _unknown_default_branch(_harness: Harness) -> tuple[str, ...]:
    return ("--default-branch", "no-such-branch")


@needs_codex
@pytest.mark.parametrize("break_base", [_remove_origin, _unknown_default_branch])
def test_a_back_fill_that_cannot_compute_the_base_writes_nothing(
    harness: Harness,
    tmp_path: Path,
    break_base: Callable[[Harness], tuple[str, ...]],
) -> None:
    merged = _merge_main(harness, tmp_path)
    path = _write_pre_change_ledger(harness, fork_point=merged.fork_point)
    before = _snapshot(path)
    calls = harness.spy_run_review()

    result, _runner = harness.invoke([], *break_base(harness))

    _assert_nothing_ran_or_changed(result, calls, path, before)
    assert "git fetch origin" in result.stderr


def test_a_back_fill_whose_write_fails_writes_nothing(harness: Harness) -> None:
    path = _write_pre_change_ledger(harness, fork_point="main")
    before = _snapshot(path)
    calls = harness.spy_claude_review()

    def _fail(*_args: object, **_kwargs: object) -> None:
        msg = "disk full"
        raise OSError(msg)

    harness.monkeypatch.setattr("cw.cli.review.confirm.save_ledger", _fail)

    result, _runner = harness.invoke_claude([])

    _assert_nothing_ran_or_changed(result, calls, path, before)
    assert "disk full" in result.stderr


def test_divergent_local_main_does_not_move_the_confirm_base(
    harness: Harness, tmp_path: Path
) -> None:
    """Local ``main`` lags ``origin/main``; the pin is origin-based."""
    merged = _merge_main(harness, tmp_path)
    assert _raw_diff(harness.repo, "main...HEAD") != _raw_diff(
        harness.repo, "origin/main...HEAD"
    )
    _awaiting_ledger_path(
        harness, fork_point=merged.fork_point, diff_base=merged.merge_base
    )
    calls = harness.spy_claude_review()

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output
    assert calls[0]["base_ref"] == merged.merge_base
    assert calls[0]["default_branch"] == "main"


def test_a_ledger_less_confirm_writes_no_ledger(harness: Harness) -> None:
    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output
    assert not (harness.repo / LEDGER_RELATIVE_PATH).exists()


# ---------------------------------------------------------------------------
# #2980: the shared verified_verdict mapping and resolution threading
# ---------------------------------------------------------------------------

_DELTA = ResolutionSpec(
    merge="m",
    conflicted_tree="t1",
    resolved_tree="t2",
    reviewed_sha="h",
    branch_base="b",
    branch_tip="c",
    paths=("feature.py",),
)


def test_run_round_threads_a_resolution_and_skips_the_diff_base_adapter(
    harness: Harness,
) -> None:
    original = _installed_capture_diff()
    seen: list[dict[str, object]] = []
    adapters: list[object] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        adapters.append(_installed_capture_diff())
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.codex_review.run_review", _stub)

    with pytest.raises(click.exceptions.Exit) as raised:
        confirm_cli._run_round(
            task=harness.task,
            worktree=harness.repo,
            config_branch="main",
            base_branch=_ROW_BASE,
            base_ref="main",
            model=None,
            reasoning_effort=None,
            resolution=_DELTA,
        )

    assert raised.value.exit_code == _UNAVAILABLE
    assert seen[0]["resolution"] == _DELTA
    assert adapters == [original]
    assert _installed_capture_diff() is original


def test_run_round_without_a_resolution_installs_and_restores_the_adapter(
    harness: Harness,
) -> None:
    original = _installed_capture_diff()
    adapters: list[object] = []
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        adapters.append(_installed_capture_diff())
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.codex_review.run_review", _stub)

    with pytest.raises(click.exceptions.Exit):
        confirm_cli._run_round(
            task=harness.task,
            worktree=harness.repo,
            config_branch="main",
            base_branch=_ROW_BASE,
            base_ref="main",
            model=None,
            reasoning_effort=None,
        )

    assert seen[0]["resolution"] is None
    assert adapters != [original]
    assert _installed_capture_diff() is original


def test_run_claude_round_threads_a_resolution(harness: Harness) -> None:
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    harness.patch_claude([])
    harness.monkeypatch.setattr("cw.claude_review.run_claude_review", _stub)

    with pytest.raises(click.exceptions.Exit) as raised:
        confirm_cli._run_claude_round(
            task=harness.task,
            worktree=harness.repo,
            config_branch="main",
            base_branch=_ROW_BASE,
            base_ref="main",
            model=None,
            resolution=_DELTA,
        )

    assert raised.value.exit_code == _UNAVAILABLE
    assert seen[0]["resolution"] == _DELTA


def test_run_round_forwards_the_trust_root_and_the_base_to_run_review(
    harness: Harness,
) -> None:
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    harness.monkeypatch.setattr("cw.codex_review.run_review", _stub)

    with pytest.raises(click.exceptions.Exit):
        confirm_cli._run_round(
            task=harness.task,
            worktree=harness.repo,
            config_branch="main",
            base_branch=_ROW_BASE,
            base_ref="main",
            model=None,
            reasoning_effort=None,
        )

    assert seen[0]["default_branch"] == "main"
    assert seen[0]["base_branch"] == _ROW_BASE


def test_run_claude_round_forwards_the_trust_root_and_the_base_to_run_claude_review(
    harness: Harness,
) -> None:
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    harness.patch_claude([])
    harness.monkeypatch.setattr("cw.claude_review.run_claude_review", _stub)

    with pytest.raises(click.exceptions.Exit):
        confirm_cli._run_claude_round(
            task=harness.task,
            worktree=harness.repo,
            config_branch="main",
            base_branch=_ROW_BASE,
            base_ref="main",
            model=None,
        )

    assert seen[0]["default_branch"] == "main"
    assert seen[0]["base_branch"] == _ROW_BASE


def _stub_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, list[dict[str, object]]]:
    """Both round runners replaced by recorders (``run_backend_round``'s seam)."""
    calls: dict[str, list[dict[str, object]]] = {"claude": [], "codex": []}

    def _record(backend: str) -> object:
        def _run(**kwargs: object) -> str:
            calls[backend].append(dict(kwargs))
            return f"{backend}-outcome"

        return _run

    monkeypatch.setattr(confirm_cli, "_run_claude_round", _record("claude"))
    monkeypatch.setattr(confirm_cli, "_run_round", _record("codex"))
    return calls


def _backend_round(
    backend: str,
    harness: Harness,
    *,
    reasoning_effort: str | None = None,
    delta: ResolutionSpec | None = None,
) -> object:
    return confirm_cli.run_backend_round(
        backend=backend,
        task=harness.task,
        worktree=harness.repo,
        base_branch=_ROW_BASE,
        base_ref="base",
        model="m",
        reasoning_effort=reasoning_effort,
        resolution=delta,
    )


def test_run_backend_round_launches_a_claude_round_with_the_resolution(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_rounds(monkeypatch)

    outcome = _backend_round("claude", harness, delta=_DELTA)

    assert outcome == "claude-outcome"
    assert calls["codex"] == []
    [seen] = calls["claude"]
    assert seen["base_ref"] == "base"
    assert seen["resolution"] == _DELTA
    assert "reasoning_effort" not in seen


@pytest.mark.parametrize("backend", ["claude", "codex"])
def test_run_backend_round_splits_the_base_from_the_trust_root(
    backend: str, harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_rounds(monkeypatch)

    _backend_round(backend, harness)

    [seen] = calls[backend]
    assert seen["base_branch"] == _ROW_BASE
    assert seen["config_branch"] == "main"


def test_delta_round_default_builds_a_refreshing_snapshot_context(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The delta-confirm caller omits the kwarg but must not fail closed."""
    calls = _stub_rounds(monkeypatch)

    _backend_round("codex", harness, delta=_DELTA)

    [seen] = calls["codex"]
    assert round_snapshots(seen).resolve is not read_for_stage


def _record_context_builds(
    monkeypatch: pytest.MonkeyPatch,
) -> list[dict[str, object]]:
    """Wrap ``confirm_cli.context_for_client`` with a recorder of its kwargs."""
    real = context_for_client
    seen: list[dict[str, object]] = []

    def _wrapped(*args: Any, **kwargs: Any) -> object:
        seen.append(dict(kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(confirm_cli, "context_for_client", _wrapped)
    return seen


def test_a_codex_round_builds_its_default_context_with_a_courier(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3760: the codex round refreshes an MCP-bound ticket through a courier."""
    _stub_rounds(monkeypatch)
    seen = _record_context_builds(monkeypatch)

    _backend_round("codex", harness)

    [kwargs] = seen
    assert kwargs["refresh"] is True
    assert callable(kwargs["courier"])


def test_a_claude_round_builds_its_default_context_without_a_courier(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3760: the CLI claude round keeps ``no_binding`` on a non-GitHub tracker."""
    _stub_rounds(monkeypatch)
    seen = _record_context_builds(monkeypatch)

    _backend_round("claude", harness)

    [kwargs] = seen
    assert kwargs["refresh"] is True
    assert kwargs["courier"] is None


def test_an_explicit_snapshot_context_is_not_rebuilt(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_rounds(monkeypatch)
    seen = _record_context_builds(monkeypatch)
    explicit = SnapshotContext()

    confirm_cli.run_backend_round(
        backend="codex",
        task=harness.task,
        worktree=harness.repo,
        base_branch=_ROW_BASE,
        base_ref="base",
        model="m",
        reasoning_effort=None,
        snapshots=explicit,
    )

    assert seen == []
    assert calls["codex"][0]["snapshots"] is explicit


def test_run_backend_round_launches_a_codex_round_with_the_effort_default(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_rounds(monkeypatch)
    monkeypatch.setattr(confirm_cli, "_default_reasoning_effort", lambda: "pinned")

    outcome = _backend_round("codex", harness)
    explicit = _backend_round("codex", harness, reasoning_effort="low", delta=_DELTA)

    assert (outcome, explicit) == ("codex-outcome", "codex-outcome")
    assert calls["claude"] == []
    plain, with_delta = calls["codex"]
    assert plain["reasoning_effort"] == "pinned"
    assert plain["resolution"] is None
    assert with_delta["reasoning_effort"] == "low"
    assert with_delta["resolution"] == _DELTA


def _claude_round_with_stub(
    harness: Harness, stub: object, delta: ResolutionSpec | None
) -> click.exceptions.Exit:
    harness.patch_claude([])
    harness.monkeypatch.setattr("cw.claude_review.run_claude_review", stub)
    with pytest.raises(click.exceptions.Exit) as raised:
        confirm_cli._run_claude_round(
            task=harness.task,
            worktree=harness.repo,
            config_branch="main",
            base_branch=_ROW_BASE,
            base_ref="main",
            model=None,
            resolution=delta,
        )
    return raised.value


def test_run_claude_round_gives_a_resolution_the_prompt_limit(harness: Harness) -> None:
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    _claude_round_with_stub(harness, _stub, _DELTA)

    assert seen[0]["max_prompt_chars"] == CODEX_MAX_PROMPT_CHARS


def test_run_claude_round_without_a_resolution_has_no_prompt_limit(
    harness: Harness,
) -> None:
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    _claude_round_with_stub(harness, _stub, None)

    assert seen[0]["max_prompt_chars"] is None


def test_run_claude_round_maps_an_oversized_prompt_to_exit_four(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    def _stub(**_kwargs: object) -> object:
        raise ReviewInputTooLargeError(actual_chars=12, max_chars=10)

    exited = _claude_round_with_stub(harness, _stub, _DELTA)

    assert exited.exit_code == _ROUND_FAILED
    payload = json.loads(capsys.readouterr().out)
    assert payload["round_failed"] is True
    assert payload["backend"] == "claude"
    assert payload["cause"] == "input_too_large"
    assert (payload["actual_chars"], payload["max_chars"]) == (12, 10)


def test_verified_verdict_returns_the_verdict_and_reason(harness: Harness) -> None:
    verdict = ReviewVerdict.model_validate(
        json.loads(consolidated_verdict(sha=harness.head()).model_dump_json())
    )
    outcome = confirm_cli.RoundOutcome(
        make_codex_blocked(
            ticket_id=_TICKET,
            worktree=harness.repo,
            reason="codex_must_fix_findings",
            retry_eligible=False,
            details="one MUST_FIX",
        ),
        verdict,
        None,
    )
    before = take_snapshot(harness.repo)

    got, reason = confirm_cli.verified_verdict(
        backend="codex",
        worktree=harness.repo,
        before=before,
        outcome=outcome,
        tolerated=frozenset(),
        recovery_refs=[],
    )

    assert got == verdict
    assert reason == "codex_must_fix_findings"


def test_verified_verdict_exits_four_on_a_mutated_worktree(harness: Harness) -> None:
    before = take_snapshot(harness.repo)
    commit_tracked_file(harness.repo, "late.py")
    outcome = confirm_cli.RoundOutcome(
        make_codex_blocked(
            ticket_id=_TICKET,
            worktree=harness.repo,
            reason="x",
            retry_eligible=False,
            details="",
        ),
        None,
        None,
    )

    with pytest.raises(click.exceptions.Exit) as raised:
        confirm_cli.verified_verdict(
            backend="codex",
            worktree=harness.repo,
            before=before,
            outcome=outcome,
            tolerated=frozenset(),
            recovery_refs=[],
        )

    assert raised.value.exit_code == _ROUND_FAILED


@pytest.mark.parametrize(
    ("refs", "expected"), [(["refs/cw/x"], ["refs/cw/x"]), ([], None)]
)
def test_a_guard_refusal_exits_four_with_the_pinned_refs(
    harness: Harness,
    capsys: pytest.CaptureFixture[str],
    refs: list[str],
    expected: list[str] | None,
) -> None:
    """#4249: the restored tree compares clean, so the reason keeps exit 4."""
    before = take_snapshot(harness.repo)
    outcome = confirm_cli.RoundOutcome(
        make_codex_blocked(
            ticket_id=_TICKET,
            worktree=harness.repo,
            reason=READ_ONLY_ROLE_WROTE,
            retry_eligible=False,
            details="role=Security Reviewer paths: x.py",
        ),
        None,
        None,
    )

    with pytest.raises(click.exceptions.Exit) as raised:
        confirm_cli.verified_verdict(
            backend="codex",
            worktree=harness.repo,
            before=before,
            outcome=outcome,
            tolerated=frozenset(),
            recovery_refs=refs,
        )

    assert raised.value.exit_code == _ROUND_FAILED
    payload = json.loads(capsys.readouterr().out)
    assert payload["cause"] == "worktree_mutated"
    assert payload.get("recovery_refs") == expected


@needs_codex
def test_github_tracked_confirm_refreshes_once_and_binds_the_refreshed_comment(
    harness: Harness,
) -> None:
    """#3712: GitHub parity. The pass refreshes the snapshot, one fetch for the
    one pass, and its prompt carries a comment only the refresh brought in."""
    asked = github_tracked(harness)
    calls = harness.spy_run_review()

    # The refresh renders the ticket context, which adds a reviewer role.
    result, runner = harness.invoke([_ok_result()] * (len(harness.roles) + 2))

    assert result.exit_code == 0, result.output
    assert asked == [_TICKET]
    assert round_snapshots(calls[0]).github is True
    prompts = [str(call["stdin"]) for call in runner.calls]
    assert any("Round-2 plan approved by the orchestrator" in p for p in prompts)


@needs_codex
def test_non_github_confirm_does_not_refresh(harness: Harness) -> None:
    """#3712: an unset tracker never fetches; the pass reads the row's snapshot."""
    fetches: list[str] = []
    harness.monkeypatch.setattr(
        "cw.ticket_snapshot._fetch.fetch_issue_snapshot",
        lambda ticket_id, *_a, **_k: fetches.append(ticket_id),
    )
    calls = harness.spy_run_review()

    result, _runner = harness.invoke(harness.all_roles(_ok_result()))

    assert result.exit_code == 0, result.output
    assert fetches == []
    assert round_snapshots(calls[0]).github is False
    # The row has no snapshot: one degraded read, and the pass still ran.
    (event,) = read_events(event_types=[OrchestratorEventType.TICKET_SNAPSHOT_DEGRADED])
    assert event.payload["kind"] == "read_untrusted"


# ---------------------------------------------------------------------------
# review.tolerated_worktree_paths (#3693): the call-level mutation check
# ---------------------------------------------------------------------------

_TOLERATED = "tol.py"


def _rewrite_tolerated(repo: Path) -> None:
    (repo / _TOLERATED).write_text("a reviewer rewrote this\n", encoding="utf-8")


def _rewrite_tolerated_and_stray(repo: Path) -> None:
    _rewrite_tolerated(repo)
    _dirty_untracked(repo)


def test_a_tolerated_path_rewritten_across_the_call_is_not_worktree_mutated(
    harness: Harness,
) -> None:
    commit_tracked_file(harness.repo, _TOLERATED)
    tolerate_paths(harness, _TOLERATED)
    harness.spy_claude_review(after=_rewrite_tolerated)

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output
    assert _payload(result)["available"] is True


def test_the_same_path_unlisted_is_worktree_mutated(harness: Harness) -> None:
    commit_tracked_file(harness.repo, _TOLERATED)
    harness.spy_claude_review(after=_rewrite_tolerated)

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    _assert_round_failed(result, "worktree_mutated", backend="claude")


def test_a_tolerated_rewrite_plus_a_stray_file_is_worktree_mutated(
    harness: Harness,
) -> None:
    commit_tracked_file(harness.repo, _TOLERATED)
    tolerate_paths(harness, _TOLERATED)
    harness.spy_claude_review(after=_rewrite_tolerated_and_stray)

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    _assert_round_failed(result, "worktree_mutated", backend="claude")


def test_a_tolerated_path_dirty_before_the_call_is_not_a_false_mutation(
    harness: Harness,
) -> None:
    """Both snapshots filter alike: a path dirty at entry must not read as a change."""
    dirty_tracked_file(harness.repo, _TOLERATED)
    tolerate_paths(harness, _TOLERATED)

    result, _runner = harness.invoke_claude(_claude_results(harness, rest=_claude_ok()))

    assert result.exit_code == 0, result.output
    assert _payload(result)["available"] is True


@needs_codex
def test_a_tolerated_path_rewritten_across_a_codex_call_is_not_worktree_mutated(
    harness: Harness,
) -> None:
    commit_tracked_file(harness.repo, _TOLERATED)
    tolerate_paths(harness, _TOLERATED)
    harness.spy_run_review(after=_rewrite_tolerated)

    result, _runner = harness.invoke(harness.all_roles(_ok_result()))

    assert result.exit_code == 0, result.output


def test_a_claude_role_rewriting_a_tolerated_path_is_not_worktree_mutated(
    harness: Harness,
) -> None:
    """End to end: the per-role check inside the round also gets the list."""
    commit_tracked_file(harness.repo, _TOLERATED)
    tolerate_paths(harness, _TOLERATED)
    runner = harness.patch_claude(_claude_results(harness, rest=_claude_ok()))
    runner.side_effect = _rewrite_tolerated

    result = harness.cli.invoke(main, harness.args("--backend", "claude"))

    assert result.exit_code == 0, result.output
    assert _payload(result)["available"] is True


def test_a_claude_role_rewriting_an_unlisted_path_is_worktree_mutated(
    harness: Harness,
) -> None:
    commit_tracked_file(harness.repo, _TOLERATED)
    runner = harness.patch_claude(_claude_results(harness, rest=_claude_ok()))
    runner.side_effect = _rewrite_tolerated

    result = harness.cli.invoke(main, harness.args("--backend", "claude"))

    _assert_round_failed(result, "worktree_mutated", backend="claude")


def test_run_claude_round_forwards_tolerated_to_run_claude_review(
    harness: Harness,
) -> None:
    seen: list[dict[str, object]] = []

    def _stub(**kwargs: object) -> object:
        seen.append(dict(kwargs))
        raise OSError(_STOP)

    harness.patch_claude([])
    harness.monkeypatch.setattr("cw.claude_review.run_claude_review", _stub)
    with pytest.raises(click.exceptions.Exit):
        confirm_cli._run_claude_round(
            task=harness.task,
            worktree=harness.repo,
            config_branch="main",
            base_branch=_ROW_BASE,
            base_ref="main",
            model=None,
            tolerated=frozenset({_TOLERATED}),
        )

    assert seen[0]["tolerated"] == frozenset({_TOLERATED})


def test_run_backend_round_threads_tolerated_and_refs_to_both_rounds(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4249: both backends' role guards filter the tolerated paths."""
    calls = _stub_rounds(monkeypatch)
    refs: list[str] = []

    for backend in ("claude", "codex"):
        confirm_cli.run_backend_round(
            backend=backend,
            task=harness.task,
            worktree=harness.repo,
            base_branch=_ROW_BASE,
            base_ref="base",
            model="m",
            reasoning_effort=None,
            tolerated=frozenset({_TOLERATED}),
            recovery_refs=refs,
        )

    [claude_call] = calls["claude"]
    assert claude_call["tolerated"] == frozenset({_TOLERATED})
    assert claude_call["recovery_refs"] is refs
    [codex_call] = calls["codex"]
    assert codex_call["tolerated"] == frozenset({_TOLERATED})
    assert codex_call["recovery_refs"] is refs


def test_verified_verdict_requires_tolerated_explicitly() -> None:
    """No default: a caller that forgets it fails loudly, not silently unfiltered."""
    parameter = inspect.signature(confirm_cli.verified_verdict).parameters["tolerated"]
    assert parameter.default is inspect.Parameter.empty
