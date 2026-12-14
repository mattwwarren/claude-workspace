"""Tests for cw.codex_background — CodexExecutor's backgrounded review worker (#1727).

Covers the concerns the module owns: the daemon-thread launcher plus its
outstanding-thread registry, the bounded join the dispatch loop's shutdown path
drains that registry with, the moved Step 3/4/4b/5 unit of work
(``_run_codex_review_and_complete``) on both its success and exception branches,
and the helper that unit of work is the sole consumer of —
``_resolve_codex_fix_loop_enabled``. The verdict comment enqueue
(``_post_daemon_verdict_comment``) and the verdict persist helpers moved to
``cw.codex_review_persist`` (#2807) and are tested in
``tests/test_codex_review_persist.py``.
"""

from __future__ import annotations

import contextlib
import itertools
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import ANY, MagicMock, patch

import pytest

from cw import codex_background
from cw.auto_dev_result import AutoDevResult
from cw.blocked_result import UNEXPECTED_ERROR, make_blocked
from cw.claude_review import CLAUDE_REVIEWER_LABEL, ClaudeRunResult
from cw.codex_background import (
    _DEFAULT_CODEX_REVIEW_TIER_ENABLED,
    CodexFixLoopResolution,
    _default_background,
    _resolve_claim_tier_enabled,
    _resolve_codex_fix_loop,
    _resolve_codex_fix_loop_enabled,
    _resolve_codex_fix_loop_growth_guard_enabled,
    _resolve_codex_fix_loop_stall_cycles,
    _resolve_disposition_drift_check_enabled,
    _run_codex_review_and_complete,
    _stamp_session_id_on_running_task,
    _start_daemon_thread,
    _sync_finding_dispositions_to_running_task,
    join_outstanding_codex_threads,
)
from cw.codex_clean_confirm import CleanConfirmOutcome
from cw.codex_fix_loop.convergence import _open_finding_key
from cw.codex_fix_loop.divergence import _DIVERGENCE_STALL_CYCLES
from cw.codex_fix_loop.rounds import CycleRound
from cw.codex_loop_rounds import LoopRoundRecorder
from cw.codex_review import (
    _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS,
    CODEX_CONVERGENCE_LEDGER_ERROR,
    CODEX_MAX_PROMPT_CHARS,
    CODEX_MUST_FIX_FINDINGS,
    CODEX_REVIEW_UNPARSEABLE,
    CODEX_REVIEW_WORKTREE_MUTATED,
    CODEX_REVIEWER_LABEL,
    CODEX_UNPUSHED_AT_EXIT,
    make_codex_blocked,
    synthesize_codex_review_result,
)
from cw.codex_review_persist import (
    REVIEW_UNPARSEABLE_ARTIFACT_RELATIVE_PATH,
    REVIEW_VERDICT_OWNER_STAMP_FORMAT,
    _persist_review_verdict,
)
from cw.codex_usage import UsageAccumulator
from cw.config import load_state, save_state
from cw.dev_queue import add_ticket, load_dev_queue, save_dev_queue
from cw.dispatch_state import load_executor_blocked_markers
from cw.events import read_events
from cw.models import (
    ClientConfig,
    CwState,
    DevQueueStore,
    LaneConfig,
    LastResultSource,
    OrchestratorConfig,
    OrchestratorEvent,
    OrchestratorEventType,
    QueueItemStatus,
    SessionStatus,
    Stage,
    TicketTask,
)
from cw.models.client import ReviewConfig
from cw.models.usage import (
    SessionUsage,
    TurnUsage,
    UsageStage,
    UsageState,
    UsageUnavailable,
    UsageUnavailableReason,
)
from cw.review_convergence import LEDGER_RELATIVE_PATH, load_ledger
from cw.review_finding_dispositions import FindingDisposition, _disposition_key
from cw.review_findings import (
    REVIEW_VERDICT_JSON_RELATIVE_PATH,
    AcceptedFinding,
    ReviewVerdictEnvelope,
    consolidate_verdict,
)
from cw.stage_verification.growth import (
    DEFAULT_CUMULATIVE_GROWTH_BUDGET_LINES,
    DEFAULT_GROWTH_BUDGET_LINES,
    RunGrowth,
)
from cw.ticket_snapshot import _binding
from cw.ticket_snapshot._refresh import read_for_stage
from tests._claude_review_helpers import RoleAwareClaudeRunner, review_envelope
from tests._codex_review_helpers import _doc_json, _finding_payload, _loop_verdict
from tests._review_convergence_helpers import (
    dirty_confirm_ledger,
    fresh_ledger,
    record,
    write_ledger,
)
from tests._shared.cli_preflight import _write_tracker_config
from tests._shared.default_paths import default_path
from tests._shared.git_repos import commit_tracked_file, git_in
from tests._shared.review_builders import _make_diff, _make_finding, _make_reviewer_doc
from tests._shared.session_seeding import _make_daemon_session

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from cw.codex_runner import CodexRunResult
    from cw.review_findings import ReviewVerdict


@pytest.fixture(autouse=True)
def _no_real_gh_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test in this module may run a real ``gh api user`` (#2633).

    Patches the name ``ticket_snapshot._binding`` imports and looks up at call
    time: the context ``codex_background`` builds resolves the login there.
    """
    monkeypatch.setattr(
        "cw.ticket_snapshot._binding.resolve_operator_login",
        MagicMock(return_value="operator-login"),
    )


@pytest.fixture(autouse=True)
def _no_real_snapshot_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test in this module may launch ``gh`` for a snapshot refresh (#3712)."""
    monkeypatch.setattr(
        "cw.ticket_snapshot._fetch.fetch_issue_snapshot", lambda *_a, **_kw: None
    )


@pytest.fixture(autouse=True)
def _drain_registry() -> Iterator[None]:
    """Never let a test leak a registered thread into the next one."""
    yield
    join_outstanding_codex_threads(timeout_seconds=5.0)
    with codex_background._outstanding_lock:
        codex_background._outstanding.clear()


def _registry_len() -> int:
    with codex_background._outstanding_lock:
        return len(codex_background._outstanding)


# ---------------------------------------------------------------------------
# _start_daemon_thread / _default_background / the outstanding registry
# ---------------------------------------------------------------------------


def test_start_daemon_thread_runs_fn_and_deregisters() -> None:
    """The launched thread runs fn and removes itself from the registry."""
    ran = threading.Event()

    _start_daemon_thread(ran.set, name="codex-test")

    assert ran.wait(timeout=5.0)
    assert join_outstanding_codex_threads(timeout_seconds=5.0) == 0
    assert _registry_len() == 0


def test_start_daemon_thread_deregisters_on_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raising fn still removes its thread from the registry (finally:).

    In production nothing reaches this branch — the only real caller,
    ``_run_codex_review_and_complete``, swallows its own exceptions — but the
    registry must not accumulate dead entries if that ever changes.
    ``threading.excepthook`` is silenced so the deliberate traceback is not
    reported by pytest against whichever test happens to run next.
    """
    entered = threading.Event()
    msg = "boom"

    def _boom() -> None:
        entered.set()
        raise RuntimeError(msg)

    monkeypatch.setattr(threading, "excepthook", lambda _args: None)
    _start_daemon_thread(_boom, name="codex-test-exc")

    assert entered.wait(timeout=5.0)
    assert join_outstanding_codex_threads(timeout_seconds=5.0) == 0
    assert _registry_len() == 0


def test_thread_is_registered_while_still_running() -> None:
    """A thread blocked mid-work is visible in the registry (R7(b))."""
    release = threading.Event()
    started = threading.Event()

    def _blocked() -> None:
        started.set()
        release.wait(timeout=10.0)

    _start_daemon_thread(_blocked, name="codex-test-blocked")
    assert started.wait(timeout=5.0)

    assert _registry_len() == 1

    release.set()
    assert join_outstanding_codex_threads(timeout_seconds=5.0) == 0
    assert _registry_len() == 0


def test_default_background_starts_a_daemon_thread() -> None:
    """_default_background is the production seam: a daemon thread, not inline."""
    seen: dict[str, object] = {}
    done = threading.Event()

    def _capture() -> None:
        current = threading.current_thread()
        seen["daemon"] = current.daemon
        seen["name"] = current.name
        seen["is_main"] = current is threading.main_thread()
        done.set()

    _default_background(_capture)

    assert done.wait(timeout=5.0)
    assert seen["daemon"] is True
    assert seen["is_main"] is False
    assert seen["name"] == "codex-review"


# ---------------------------------------------------------------------------
# join_outstanding_codex_threads (R7(b))
# ---------------------------------------------------------------------------


def test_join_returns_zero_when_thread_finishes_within_timeout() -> None:
    done = threading.Event()
    _start_daemon_thread(done.set, name="codex-quick")

    assert join_outstanding_codex_threads(timeout_seconds=5.0) == 0


def test_join_returns_count_still_running_past_deadline() -> None:
    """A thread still blocked at the deadline is counted, not waited out."""
    release = threading.Event()
    started = threading.Event()

    def _blocked() -> None:
        started.set()
        release.wait(timeout=10.0)

    _start_daemon_thread(_blocked, name="codex-slow")
    assert started.wait(timeout=5.0)

    assert join_outstanding_codex_threads(timeout_seconds=0.05) == 1

    # Release and join for real so the thread does not leak into other tests.
    release.set()
    assert join_outstanding_codex_threads(timeout_seconds=5.0) == 0


def test_join_budget_is_shared_across_threads_not_per_thread() -> None:
    """Two blocked threads consume one deadline, not one deadline each.

    Exercises the ``remaining <= 0`` short-circuit: the second thread is never
    joined at all, because the first already spent the whole budget.
    """
    release = threading.Event()
    started = threading.Barrier(3, timeout=5.0)

    def _blocked() -> None:
        started.wait()
        release.wait(timeout=10.0)

    _start_daemon_thread(_blocked, name="codex-slow-1")
    _start_daemon_thread(_blocked, name="codex-slow-2")
    started.wait()

    elapsed_start = time.monotonic()
    assert join_outstanding_codex_threads(timeout_seconds=0.1) == 2
    # Well under 2 x the budget, i.e. the budget was not spent twice.
    assert time.monotonic() - elapsed_start < 1.0

    release.set()
    assert join_outstanding_codex_threads(timeout_seconds=5.0) == 0


def test_join_with_empty_registry_returns_zero() -> None:
    assert join_outstanding_codex_threads(timeout_seconds=0.01) == 0


def test_join_timeout_default_is_bounded_and_short() -> None:
    """The chosen default is a clean-exit budget, not a wait-out-the-review one."""
    assert 0 < codex_background._CODEX_BACKGROUND_JOIN_TIMEOUT_SECONDS <= 30.0


# ---------------------------------------------------------------------------
# R3 docstring breadcrumb — precedent named, ADR trigger flagged
# ---------------------------------------------------------------------------


def test_module_docstring_names_the_threading_precedent() -> None:
    """R3: no ADR, but the second occurrence must name the first one."""
    doc = codex_background.__doc__ or ""
    assert "fire_push_notification" in doc
    assert "ADR" in doc


# ---------------------------------------------------------------------------
# _run_codex_review_and_complete — the moved Step 3/4/4b/5 unit of work
# ---------------------------------------------------------------------------


def _seed_session(sid: str, client_name: str = "test") -> None:
    save_state(CwState(sessions=[_make_daemon_session(id=sid, client=client_name)]))


def _minus_stage_facts(
    persisted: AutoDevResult, original: AutoDevResult
) -> AutoDevResult:
    """*persisted* with the fields #3056 stamps at the door put back as *original*'s."""
    return persisted.model_copy(
        update={
            "plan_source": original.plan_source,
            "fork_point_sha": original.fork_point_sha,
            "commits": original.commits,
            "friction_highlights": original.friction_highlights,
        }
    )


def _client(worktree: Path) -> ClientConfig:
    return ClientConfig(name="test", workspace_path=worktree, default_branch="main")


class _UnusedRunner:
    """CodexRunner stand-in for tests that patch run_review_with_fix_loop out."""

    def run(
        self,
        worktree: Path,
        argv: list[str],
        timeout_seconds: int | None,
        *,
        stdin: str | None = None,
    ) -> CodexRunResult:
        raise AssertionError(self.run.__doc__)


def _run(
    *,
    sid: str,
    task: TicketTask,
    worktree: Path,
    client: ClientConfig,
    wall_clock_budget_seconds: int | None = None,
) -> None:
    _run_codex_review_and_complete(
        runner=_UnusedRunner(),
        task=task,
        worktree=worktree,
        client=client,
        wall_clock_budget_seconds=wall_clock_budget_seconds,
        sid=sid,
        sess_name=f"{client.name}/auto-dev/{task.ticket_id}",
        config_model=None,
        config_reasoning_effort=None,
    )


def _assert_enqueue_context(kwargs: dict[str, object], worktree: Path) -> None:
    """#3707: both post sites pass the client and no runner or worktree (no turn)."""
    assert kwargs["client"] == _client(worktree)
    assert "runner" not in kwargs
    assert "worktree" not in kwargs


def test_run_codex_review_and_complete_success_path(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """Success: result persisted through the door, SESSION_COMPLETED emitted."""
    worktree = make_git_repo("wt-bg-success")
    _seed_session("bg-ok")
    task = TicketTask(ticket_id="T-ok", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-ok",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )

    events: list[object] = []
    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ) as fix_loop_mock,
        patch(
            "cw.codex_background._record_orchestrator_event",
            side_effect=lambda *args, **_kw: events.append(args[0]),
        ),
        # #2280: verdict=None now takes the zero-documents park/post branch
        # (see test_run_codex_review_and_complete_posts_one_line_comment_
        # when_verdict_is_none below) — patched here so this general
        # success-path test stays hermetic instead of shelling out to gh.
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run(sid="bg-ok", task=task, worktree=worktree, client=_client(worktree))

    fix_loop_mock.assert_called_once()
    assert fix_loop_mock.call_args.kwargs["session_id"] == "bg-ok"
    # #2867: the lane binds the codex prompt limit, so cycle 0 shards a diff
    # over it instead of sending a prompt the backend rejects.
    assert fix_loop_mock.call_args.kwargs["max_prompt_chars"] == CODEX_MAX_PROMPT_CHARS
    session = load_state().sessions[0]
    assert session.status is SessionStatus.COMPLETED
    assert session.last_result_source is LastResultSource.EXECUTOR_DIRECT
    persisted = AutoDevResult.model_validate(session.last_result)
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_REVIEW_UNPARSEABLE
    assert len(events) == 1
    post_mock.assert_called_once()


def _run_with_usage(
    *, sid: str, task: TicketTask, worktree: Path, usage: UsageAccumulator
) -> None:
    _run_codex_review_and_complete(
        runner=_UnusedRunner(),
        task=task,
        worktree=worktree,
        client=_client(worktree),
        wall_clock_budget_seconds=None,
        sid=sid,
        sess_name=f"test/auto-dev/{task.ticket_id}",
        config_model=None,
        config_reasoning_effort=None,
        usage=usage,
    )


def _usage_acc(sid: str, ticket_id: str) -> UsageAccumulator:
    return UsageAccumulator(sid, ticket_id, {})


def test_review_thread_persists_usage_and_flushes_the_late_tracker_io_turn(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    """#3063: the door writes the pre-post usage; one late flush adds the post turn."""
    worktree = make_git_repo("wt-bg-usage")
    _seed_session("bg-usage")
    task = TicketTask(ticket_id="T-usage", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-usage",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    acc = _usage_acc("bg-usage", "T-usage")
    acc.record_turn(
        UsageStage.REVIEW_ROLE,
        "security",
        "gpt-x",
        TurnUsage(1000, 0, 0, 100, 0),
        completed=True,
    )
    door_usage: list[object] = []
    events: list[object] = []

    def _post(*_args: object, **_kwargs: object) -> None:
        door_usage.append(load_state().sessions[0].usage)
        acc.record_turn(
            UsageStage.TRACKER_IO,
            "tracker_io",
            "unknown",
            UsageUnavailable(UsageUnavailableReason.NO_OUTPUT),
            completed=True,
        )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ),
        patch(
            "cw.codex_background._record_orchestrator_event",
            side_effect=lambda *_args, **_kw: events.append(
                load_state().sessions[0].usage
            ),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment", side_effect=_post),
    ):
        _run_with_usage(sid="bg-usage", task=task, worktree=worktree, usage=acc)

    # At the post, the door had already persisted the review-role usage only.
    before = door_usage[0]
    assert isinstance(before, SessionUsage)
    assert set(before.by_stage) == {UsageStage.REVIEW_ROLE}
    assert before.unavailable_turns == 0
    # SESSION_COMPLETED fires after the late flush rewrote the superset.
    (at_event,) = events
    assert isinstance(at_event, SessionUsage)
    assert at_event.unavailable_turns == 1
    final = load_state().sessions[0].usage
    assert final == at_event
    # The late turn is in Session.usage only, never in the persisted friction.
    persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    assert not any(
        f.startswith("usage_unavailable") for f in persisted.friction_highlights
    )


def test_review_thread_adds_the_unavailable_friction_token_before_the_door(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    worktree = make_git_repo("wt-bg-usage-friction")
    _seed_session("bg-uf")
    task = TicketTask(ticket_id="T-uf", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-uf",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    acc = _usage_acc("bg-uf", "T-uf")
    acc.record_turn(
        UsageStage.REVIEW_ROLE,
        "security",
        "gpt-x",
        UsageUnavailable(UsageUnavailableReason.NO_USAGE_BLOCK),
        completed=True,
    )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ),
        patch("cw.codex_background._record_orchestrator_event"),
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run_with_usage(sid="bg-uf", task=task, worktree=worktree, usage=acc)

    session = load_state().sessions[0]
    persisted = AutoDevResult.model_validate(session.last_result)
    assert persisted.friction_highlights[-1] == (
        "usage_unavailable: 1 completed codex turn(s) reported no token usage "
        "(reason=no_usage_block)"
    )
    assert session.usage is not None
    assert session.usage.state is UsageState.UNAVAILABLE


def test_review_thread_crash_still_persists_the_tokens_it_spent(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    worktree = make_git_repo("wt-bg-usage-crash")
    _seed_session("bg-crash")
    task = TicketTask(ticket_id="T-crash", client="test", stage=Stage.REVIEW)
    acc = _usage_acc("bg-crash", "T-crash")
    acc.record_turn(
        UsageStage.REVIEW_ROLE,
        "security",
        "gpt-x",
        TurnUsage(1000, 0, 0, 100, 0),
        completed=True,
    )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=RuntimeError("boom"),
        ),
        patch("cw.codex_background.revert_claimed_row_after_unexpected_error"),
    ):
        _run_with_usage(sid="bg-crash", task=task, worktree=worktree, usage=acc)

    usage = load_state().sessions[0].usage
    assert usage is not None
    assert usage.total_tokens == 1100


def test_run_codex_review_and_complete_posts_verdict_comment(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """Step 4b still runs from the background thread when a verdict exists."""
    worktree = make_git_repo("wt-bg-verdict")
    _seed_session("bg-verdict")
    task = TicketTask(ticket_id="T-v", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-v",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    verdict = consolidate_verdict(
        [_make_reviewer_doc(_make_finding(severity="MUST_FIX"))],
        _make_diff(),
        reviewed_sha="deadbeef",
    )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, verdict),
        ),
        patch("cw.codex_background.render_verdict_comment", return_value="rendered"),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run(sid="bg-verdict", task=task, worktree=worktree, client=_client(worktree))

    post_mock.assert_called_once()
    assert post_mock.call_args.args[0] == "T-v"
    assert post_mock.call_args.args[1] == "rendered"
    # #2095: the tracker is resolved from the client's workspace (None here --
    # no project-config.yaml -- so the GitHub post still fires, fail-open) and
    # the durable copy is written before the post is attempted.
    _assert_enqueue_context(post_mock.call_args.kwargs, worktree)
    artifact = post_mock.call_args.kwargs["artifact_path"]
    assert artifact == worktree / ".claude" / "review-verdict.md"
    written = artifact.read_text(encoding="utf-8")
    assert (
        written.splitlines()[0]
        == REVIEW_VERDICT_OWNER_STAMP_FORMAT.format(
            ticket_id="T-v", reviewed_sha="deadbeef"
        ).splitlines()[0]
    )
    assert written.endswith("rendered")
    # #2223: the structured verdict envelope lands beside the rendered .md,
    # through _persist_structured_review_verdict -- a plain
    # _persist_worktree_artifact write with NO ownership-comment prefix
    # (round 2 correction of round 1: that prefix made the file invalid
    # JSON). Ownership rides as native fields instead.
    json_written = (worktree / REVIEW_VERDICT_JSON_RELATIVE_PATH).read_text(
        encoding="utf-8"
    )
    envelope = ReviewVerdictEnvelope.model_validate_json(json_written)
    assert envelope.ticket_id == "T-v"
    assert envelope.verdict.reviewed_sha == "deadbeef"


def test_run_codex_review_and_complete_posts_one_line_comment_when_verdict_is_none(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """#2280: a zero-documents park (verdict=None) now persists + posts too.

    Before this ticket, Step 4b's ``if verdict is not None:`` gate meant a
    park where every reviewer failed left no worktree artifact and no ticket
    comment -- the operator saw only the coarse ``codex_review_unparseable``
    reason with nothing to diagnose it. The new ``elif result.blocker is not
    None:`` arm reuses ``result.blocker.details`` (already the per-role
    ``role (reason)`` summary ``_format_failures_detail`` built) as the
    comment text, mirroring the existing verdict-present branch's shape.
    """
    worktree = make_git_repo("wt-bg-unparseable")
    _seed_session("bg-unparseable")
    task = TicketTask(ticket_id="T-up", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-up",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        details="editor (codex_timeout); reviewer (codex_timeout)",
        stage_reached="stage3_review",
    )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run(
            sid="bg-unparseable", task=task, worktree=worktree, client=_client(worktree)
        )

    post_mock.assert_called_once()
    assert post_mock.call_args.args[0] == "T-up"
    assert (
        post_mock.call_args.args[1]
        == "editor (codex_timeout); reviewer (codex_timeout)"
    )
    _assert_enqueue_context(post_mock.call_args.kwargs, worktree)
    artifact = post_mock.call_args.kwargs["artifact_path"]
    assert artifact == worktree / ".claude" / "review-verdict-unparseable.md"
    written = artifact.read_text(encoding="utf-8")
    assert "codex_review_unparseable" in written
    assert "editor (codex_timeout); reviewer (codex_timeout)" in written


def test_run_codex_review_and_complete_skips_render_when_verdict_is_none(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """#2280: no ``ReviewVerdict`` means nothing for the renderer to render.

    ``render_verdict_comment`` needs a ``ReviewVerdict`` -- there is none on
    the zero-documents path -- so the new ``elif`` arm must not call it.
    ``_persist_review_verdict`` DOES still run on this path (#2280 round 2):
    it is the shared writer :func:`_persist_unparseable_artifact` delegates
    to, pointed at the unparseable artifact's own path.
    """
    worktree = make_git_repo("wt-bg-unparseable-skip")
    _seed_session("bg-unparseable-skip")
    task = TicketTask(ticket_id="T-ups", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-ups",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        details="reviewer (invalid_json)",
        stage_reached="stage3_review",
    )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ),
        patch("cw.codex_background.render_verdict_comment") as render_mock,
        # The shared writer _persist_unparseable_artifact delegates to is
        # looked up in cw.codex_review_persist, where both now live (#2807).
        patch(
            "cw.codex_review_persist._persist_review_verdict",
            wraps=_persist_review_verdict,
        ) as persist_mock,
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run(
            sid="bg-unparseable-skip",
            task=task,
            worktree=worktree,
            client=_client(worktree),
        )

    render_mock.assert_not_called()
    persist_mock.assert_called_once_with(
        worktree,
        ANY,
        ticket_id="T-ups",
        reviewed_sha=ANY,
        relative_path=REVIEW_UNPARSEABLE_ARTIFACT_RELATIVE_PATH,
    )


def test_run_codex_review_and_complete_skips_structured_verdict_when_verdict_is_none(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """#2223: no ReviewVerdict means no structured JSON artifact to write —
    only the unparseable-park .md artifact lands."""
    worktree = make_git_repo("wt-bg-no-json")
    _seed_session("bg-no-json")
    task = TicketTask(ticket_id="T-nj", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-nj",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        details="reviewer (invalid_json)",
        stage_reached="stage3_review",
    )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run(
            sid="bg-no-json",
            task=task,
            worktree=worktree,
            client=_client(worktree),
        )

    assert not (worktree / REVIEW_VERDICT_JSON_RELATIVE_PATH).exists()
    assert (worktree / REVIEW_UNPARSEABLE_ARTIFACT_RELATIVE_PATH).exists()


def test_run_codex_review_and_complete_writes_structured_verdict_json_on_must_fix_park(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """#2223 repro: fix loop disabled, cycle-0 verdict blocking, park on
    CODEX_MUST_FIX_FINDINGS — the structured verdict must still land so an
    operator adjudicating the park has ``check-voided``'s evidence anchor."""
    worktree = make_git_repo("wt-bg-must-fix-json")
    _seed_session("bg-must-fix-json")
    task = TicketTask(ticket_id="T-mf", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-mf",
        worktree=worktree,
        reason=CODEX_MUST_FIX_FINDINGS,
        stage_reached="stage3_review",
    )
    verdict = consolidate_verdict(
        [_make_reviewer_doc(_make_finding(severity="MUST_FIX"))],
        _make_diff(),
        reviewed_sha="deadbeef",
    )
    assert verdict.blocking is True

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, verdict),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run(
            sid="bg-must-fix-json",
            task=task,
            worktree=worktree,
            client=_client(worktree),
        )

    json_written = (worktree / REVIEW_VERDICT_JSON_RELATIVE_PATH).read_text(
        encoding="utf-8"
    )
    # #2223 round 2: no ownership-comment prefix — the file is plain JSON.
    envelope = ReviewVerdictEnvelope.model_validate_json(json_written)
    assert envelope.ticket_id == "T-mf"
    assert envelope.verdict.must_fix[0].evidence == "def broken():"
    assert envelope.verdict.accepted[0].finding.evidence == "def broken():"


def test_run_codex_review_and_complete_exception_path(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """Exception: session COMPLETED/blocked, task reverted, nothing re-raised.

    The worker runs on a daemon thread with no caller to catch for it, so the
    exception must NOT propagate — dispatch's own ``except`` handler (which
    used to do the revert) is no longer on this call stack.
    """
    worktree = make_git_repo("wt-bg-exc")
    _seed_session("bg-exc")
    add_ticket(
        TicketTask(
            ticket_id="T-exc",
            client="test",
            stage=Stage.REVIEW,
            status=QueueItemStatus.RUNNING,
            session_id="bg-exc",
        )
    )
    task = TicketTask(ticket_id="T-exc", client="test", stage=Stage.REVIEW)

    events: list[object] = []
    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=RuntimeError("git boom"),
        ),
        patch(
            "cw.codex_background._record_orchestrator_event",
            side_effect=lambda *args, **_kw: events.append(args[0]),
        ),
    ):
        # No pytest.raises: the worker must swallow, not propagate.
        _run(sid="bg-exc", task=task, worktree=worktree, client=_client(worktree))

    session = load_state().sessions[0]
    assert session.status is SessionStatus.COMPLETED
    persisted = AutoDevResult.model_validate(session.last_result)
    assert persisted.status == "blocked"
    assert persisted.blocker is not None
    assert persisted.blocker.reason == UNEXPECTED_ERROR
    assert persisted.next_actions == _CODEX_REVIEW_BLOCKED_NEXT_ACTIONS
    # SESSION_COMPLETED is deliberately NOT emitted on the failure branch.
    assert events == []
    # The claimed task is handed back for a later tick, with backoff stamped.
    stored = load_dev_queue().tasks[0]
    assert stored.status is QueueItemStatus.PENDING
    assert stored.session_id is None
    assert stored.spawn_error_count == 1
    assert stored.next_eligible_at is not None


def test_run_codex_review_exception_reverts_only_the_session_matched_row(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """#2219: the failure-path revert matches the review's own session id, so
    an earlier RUNNING row for the same (ticket_id, client) stays untouched."""
    worktree = make_git_repo("wt-bg-exc-dup")
    _seed_session("bg-exc-dup")
    earlier = datetime(2026, 1, 1, tzinfo=UTC)
    sibling = TicketTask(
        ticket_id="T-exc",
        client="test",
        stage=Stage.REVIEW,
        status=QueueItemStatus.RUNNING,
        session_id="bg-sibling",
        created_at=earlier,
    )
    own = TicketTask(
        ticket_id="T-exc",
        client="test",
        stage=Stage.REVIEW,
        status=QueueItemStatus.RUNNING,
        session_id="bg-exc-dup",
        created_at=earlier + timedelta(days=1),
    )
    save_dev_queue(DevQueueStore(tasks=[sibling, own]))
    sibling_before = load_dev_queue().tasks[0].model_dump()

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=RuntimeError("git boom"),
        ),
        patch("cw.codex_background._record_orchestrator_event"),
    ):
        _run(
            sid="bg-exc-dup",
            task=own.model_copy(),
            worktree=worktree,
            client=_client(worktree),
        )

    stored = {t.created_at: t for t in load_dev_queue().tasks}
    assert stored[sibling.created_at].model_dump() == sibling_before
    assert stored[own.created_at].status is QueueItemStatus.PENDING
    assert stored[own.created_at].session_id is None


# ---------------------------------------------------------------------------
# ExecutorBlockedMarker lifecycle around the review (#1742)
# ---------------------------------------------------------------------------


def test_run_codex_review_and_complete_sets_marker_and_clears_on_success(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """A marker is live for the whole review and gone once it returns (#1742)."""
    from datetime import UTC, datetime

    from cw.dispatch_state import load_executor_blocked_markers

    worktree = make_git_repo("wt-bg-marker")
    _seed_session("bg-marker")
    task = TicketTask(ticket_id="T-mark", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-mark",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    seen: list[object] = []

    def _capture_marker(**_kwargs: object) -> tuple[object, None]:
        seen.append(load_executor_blocked_markers())
        return (result, None)

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=_capture_marker,
        ),
        patch("cw.codex_background._record_orchestrator_event"),
    ):
        _run(sid="bg-marker", task=task, worktree=worktree, client=_client(worktree))

    assert len(seen) == 1
    during = seen[0]
    assert isinstance(during, dict)
    assert list(during) == ["test/T-mark"]
    marker = during["test/T-mark"]
    assert marker.client == "test"
    assert marker.ticket_id == "T-mark"
    assert marker.executor == "codex"
    assert marker.session_id == "bg-marker"
    assert abs((datetime.now(UTC) - marker.started_at).total_seconds()) < 60
    # Cleared by the finally: once the review is done.
    assert load_executor_blocked_markers() == {}


def test_run_codex_review_and_complete_clears_marker_on_exception(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """The finally: must fire on the failure branch too (#1742)."""
    from cw.dispatch_state import load_executor_blocked_markers

    worktree = make_git_repo("wt-bg-marker-exc")
    _seed_session("bg-marker-exc")
    add_ticket(
        TicketTask(
            ticket_id="T-mark-exc",
            client="test",
            stage=Stage.REVIEW,
            status=QueueItemStatus.RUNNING,
            session_id="bg-marker-exc",
        )
    )
    task = TicketTask(ticket_id="T-mark-exc", client="test", stage=Stage.REVIEW)

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=RuntimeError("git boom"),
        ),
        patch("cw.codex_background._record_orchestrator_event"),
    ):
        _run(
            sid="bg-marker-exc",
            task=task,
            worktree=worktree,
            client=_client(worktree),
        )

    assert load_executor_blocked_markers() == {}


def test_run_codex_review_and_complete_marker_cleared_after_verdict_posting(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """Marker is live during the review and cleared after Step 4b (#1742)."""
    from cw.dispatch_state import load_executor_blocked_markers

    worktree = make_git_repo("wt-bg-marker-verdict")
    _seed_session("bg-marker-verdict")
    task = TicketTask(ticket_id="T-mark-v", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-mark-v",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    verdict = consolidate_verdict(
        [_make_reviewer_doc(_make_finding(severity="MUST_FIX"))],
        _make_diff(),
        reviewed_sha="deadbeef",
    )
    during: list[int] = []

    def _capture_marker(**_kwargs: object) -> tuple[object, object]:
        during.append(len(load_executor_blocked_markers()))
        return (result, verdict)

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=_capture_marker,
        ),
        patch("cw.codex_background.render_verdict_comment", return_value="rendered"),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run(
            sid="bg-marker-verdict",
            task=task,
            worktree=worktree,
            client=_client(worktree),
        )

    assert during == [1]
    post_mock.assert_called_once()
    artifact = post_mock.call_args.kwargs["artifact_path"]
    written = artifact.read_text(encoding="utf-8")
    assert (
        written.splitlines()[0]
        == REVIEW_VERDICT_OWNER_STAMP_FORMAT.format(
            ticket_id="T-mark-v", reviewed_sha="deadbeef"
        ).splitlines()[0]
    )
    assert written.endswith("rendered")
    assert load_executor_blocked_markers() == {}


# ---------------------------------------------------------------------------
# _resolve_codex_fix_loop_enabled precedence (#1553)
# ---------------------------------------------------------------------------


def test_resolve_codex_fix_loop_enabled_lane_true_wins_regardless_of_global() -> None:
    client = ClientConfig(
        name="test",
        workspace_path=Path("/tmp/x"),
        lanes=[LaneConfig(name="trial", codex_fix_loop_enabled=True)],
    )
    task = TicketTask(ticket_id="T-1", client="test", stage=Stage.REVIEW, lane="trial")
    config = OrchestratorConfig(default_codex_fix_loop_enabled=False)

    assert _resolve_codex_fix_loop_enabled(client, task, config) is True


def test_resolve_codex_fix_loop_enabled_lane_false_overrides_global_true() -> None:
    client = ClientConfig(
        name="test",
        workspace_path=Path("/tmp/x"),
        lanes=[LaneConfig(name="trial", codex_fix_loop_enabled=False)],
    )
    task = TicketTask(ticket_id="T-1", client="test", stage=Stage.REVIEW, lane="trial")
    config = OrchestratorConfig(default_codex_fix_loop_enabled=True)

    assert _resolve_codex_fix_loop_enabled(client, task, config) is False


def test_resolve_codex_fix_loop_enabled_lane_false_global_false() -> None:
    client = ClientConfig(
        name="test",
        workspace_path=Path("/tmp/x"),
        lanes=[LaneConfig(name="trial", codex_fix_loop_enabled=False)],
    )
    task = TicketTask(ticket_id="T-1", client="test", stage=Stage.REVIEW, lane="trial")
    config = OrchestratorConfig(default_codex_fix_loop_enabled=False)

    assert _resolve_codex_fix_loop_enabled(client, task, config) is False


def test_resolve_codex_fix_loop_enabled_lane_unset_global_true() -> None:
    client = ClientConfig(
        name="test",
        workspace_path=Path("/tmp/x"),
        lanes=[LaneConfig(name="trial")],
    )
    task = TicketTask(ticket_id="T-1", client="test", stage=Stage.REVIEW, lane="trial")
    config = OrchestratorConfig(default_codex_fix_loop_enabled=True)

    assert _resolve_codex_fix_loop_enabled(client, task, config) is True


def test_resolve_codex_fix_loop_enabled_lane_unset_global_default_false() -> None:
    client = ClientConfig(
        name="test",
        workspace_path=Path("/tmp/x"),
        lanes=[LaneConfig(name="trial")],
    )
    task = TicketTask(ticket_id="T-1", client="test", stage=Stage.REVIEW, lane="trial")
    config = OrchestratorConfig()

    assert _resolve_codex_fix_loop_enabled(client, task, config) is False


def test_resolve_codex_fix_loop_enabled_unmatched_lane_falls_through_to_global() -> (
    None
):
    client = ClientConfig(
        name="test",
        workspace_path=Path("/tmp/x"),
        lanes=[LaneConfig(name="trial", codex_fix_loop_enabled=True)],
    )
    task = TicketTask(
        ticket_id="T-1", client="test", stage=Stage.REVIEW, lane="no-such-lane"
    )
    config = OrchestratorConfig(default_codex_fix_loop_enabled=True)

    assert _resolve_codex_fix_loop_enabled(client, task, config) is True


@pytest.mark.parametrize(
    ("lanes", "task_lane", "global_value", "expected"),
    [
        ([True], "trial", False, CodexFixLoopResolution(True, "lane")),
        ([True], "trial", True, CodexFixLoopResolution(True, "lane")),
        ([False], "trial", True, CodexFixLoopResolution(False, "lane")),
        ([False], "trial", False, CodexFixLoopResolution(False, "lane")),
        ([None], "trial", True, CodexFixLoopResolution(True, "global default")),
        ([None], "trial", False, CodexFixLoopResolution(False, "global default")),
        ([True], "no-such-lane", True, CodexFixLoopResolution(True, "global default")),
        ([], "default", False, CodexFixLoopResolution(False, "global default")),
    ],
    ids=[
        "lane-true-global-false",
        "lane-true-global-true",
        "lane-false-global-true",
        "lane-false-global-false",
        "lane-unset-global-true",
        "lane-unset-global-false",
        "undeclared-lane",
        "synthesised-default-lane",
    ],
)
def test_resolve_codex_fix_loop_reports_value_and_source(
    lanes: list[bool | None],
    task_lane: str,
    global_value: bool,
    expected: CodexFixLoopResolution,
) -> None:
    """The resolver names the winning source; the bool wrapper agrees (#2542)."""
    client = ClientConfig(
        name="test",
        workspace_path=Path("/tmp/x"),
        lanes=[LaneConfig(name="trial", codex_fix_loop_enabled=v) for v in lanes],
    )
    task = TicketTask(
        ticket_id="T-1", client="test", stage=Stage.REVIEW, lane=task_lane
    )
    config = OrchestratorConfig(default_codex_fix_loop_enabled=global_value)

    assert _resolve_codex_fix_loop(client, task, config) == expected
    assert _resolve_codex_fix_loop_enabled(client, task, config) is expected.enabled


# ---------------------------------------------------------------------------
# _resolve_claim_tier_enabled precedence (#2210)
# ---------------------------------------------------------------------------


def _claim_client(*lanes: LaneConfig) -> ClientConfig:
    return ClientConfig(
        name="test", workspace_path=default_path("x"), lanes=list(lanes)
    )


def _claim_task(lane: str = "trial") -> TicketTask:
    return TicketTask(ticket_id="T-1", client="test", stage=Stage.REVIEW, lane=lane)


@pytest.mark.parametrize(
    ("lanes", "task_lane", "master", "expected"),
    [
        # Master off is a kill switch: an armed lane cannot override it.
        (
            [LaneConfig(name="trial", codex_review_tiers={"claim_suppression": True})],
            "trial",
            False,
            False,
        ),
        # Master on, lane silent on the key -> the hardcoded-off floor.
        ([LaneConfig(name="trial")], "trial", True, False),
        (
            [LaneConfig(name="trial", codex_review_tiers={"claim_suppression": True})],
            "trial",
            True,
            True,
        ),
        (
            [LaneConfig(name="trial", codex_review_tiers={"claim_suppression": False})],
            "trial",
            True,
            False,
        ),
        # The task's lane is not declared by the client -> floor.
        (
            [LaneConfig(name="trial", codex_review_tiers={"claim_suppression": True})],
            "no-such-lane",
            True,
            False,
        ),
        # No declared lanes at all: a synthesised `default` lane carries no
        # tier map, so arming requires declaring the lane.
        ([], "default", True, False),
    ],
)
def test_resolve_claim_tier_enabled_table(
    lanes: list[LaneConfig], task_lane: str, master: bool, expected: bool
) -> None:
    config = OrchestratorConfig(codex_claim_suppression_enabled=master)
    resolved = _resolve_claim_tier_enabled(
        _claim_client(*lanes), _claim_task(task_lane), config
    )
    assert resolved is expected


def test_resolve_claim_tier_enabled_arms_only_the_named_lane() -> None:
    client = _claim_client(
        LaneConfig(name="armed", codex_review_tiers={"claim_suppression": True}),
        LaneConfig(name="quiet"),
    )
    config = OrchestratorConfig(codex_claim_suppression_enabled=True)
    assert _resolve_claim_tier_enabled(client, _claim_task("armed"), config) is True
    assert _resolve_claim_tier_enabled(client, _claim_task("quiet"), config) is False


def test_default_codex_review_tier_floor_is_off() -> None:
    assert _DEFAULT_CODEX_REVIEW_TIER_ENABLED == {"claim_suppression": False}


@pytest.mark.parametrize(
    ("lanes", "master", "expected"),
    [
        (
            [LaneConfig(name="trial", codex_review_tiers={"claim_suppression": True})],
            True,
            True,
        ),
        ([LaneConfig(name="trial")], False, False),
    ],
)
def test_run_codex_review_and_complete_forwards_claim_tier(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
    lanes: list[LaneConfig],
    master: bool,
    expected: bool,
) -> None:
    worktree = make_git_repo(f"wt-bg-claim-{master}")
    _seed_session("bg-claim")
    task = TicketTask(
        ticket_id="T-claim", client="test", stage=Stage.REVIEW, lane="trial"
    )
    result = make_blocked(
        ticket_id="T-claim",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    client = ClientConfig(
        name="test",
        workspace_path=worktree,
        default_branch="main",
        lanes=list(lanes),
    )
    with (
        patch(
            "cw.codex_background.load_effective_config",
            return_value=OrchestratorConfig(codex_claim_suppression_enabled=master),
        ),
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ) as fix_loop_mock,
    ):
        _run(sid="bg-claim", task=task, worktree=worktree, client=client)

    assert fix_loop_mock.call_args.kwargs["claim_tier_enabled"] is expected


# ---------------------------------------------------------------------------
# _resolve_disposition_drift_check_enabled + the claim-tier arming gate (#2232)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lanes", "task_lane", "global_default", "expected"),
    [
        # A lane override wins in BOTH directions — off against an on global…
        (
            [LaneConfig(name="trial", disposition_drift_check_enabled=False)],
            "trial",
            True,
            False,
        ),
        # …and on against an off one. There is no master kill switch here.
        (
            [LaneConfig(name="trial", disposition_drift_check_enabled=True)],
            "trial",
            False,
            True,
        ),
        # Lane silent on the key -> the global, which defaults ON.
        ([LaneConfig(name="trial")], "trial", True, True),
        ([LaneConfig(name="trial")], "trial", False, False),
        # The task's lane is not declared by the client -> the global.
        (
            [LaneConfig(name="trial", disposition_drift_check_enabled=False)],
            "no-such-lane",
            True,
            True,
        ),
        # No declared lanes at all: the synthesised `default` lane carries no
        # override, so the global stands. Unlike the claim tier, that is ON.
        ([], "default", True, True),
    ],
)
def test_resolve_disposition_drift_check_enabled_table(
    lanes: list[LaneConfig],
    task_lane: str,
    global_default: bool,
    expected: bool,
) -> None:
    config = OrchestratorConfig(disposition_drift_check_enabled=global_default)
    resolved = _resolve_disposition_drift_check_enabled(
        _claim_client(*lanes), _claim_task(task_lane), config
    )
    assert resolved is expected


def test_resolve_disposition_drift_check_enabled_scopes_to_the_named_lane() -> None:
    client = _claim_client(
        LaneConfig(name="off", disposition_drift_check_enabled=False),
        LaneConfig(name="quiet"),
    )
    config = OrchestratorConfig()
    assert (
        _resolve_disposition_drift_check_enabled(client, _claim_task("off"), config)
        is False
    )
    assert (
        _resolve_disposition_drift_check_enabled(client, _claim_task("quiet"), config)
        is True
    )


def _run_with_config(
    tmp_worktree: Path,
    *,
    sid: str,
    lanes: list[LaneConfig],
    config: OrchestratorConfig,
    review: ReviewConfig | None = None,
) -> MagicMock:
    """Run the review unit of work under *config*, returning the loop mock."""
    _seed_session(sid)
    task = TicketTask(
        ticket_id="T-arm", client="test", stage=Stage.REVIEW, lane="trial"
    )
    result = make_blocked(
        ticket_id="T-arm",
        worktree=tmp_worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    client = ClientConfig(
        name="test",
        workspace_path=tmp_worktree,
        default_branch="main",
        lanes=list(lanes),
        **({} if review is None else {"review": review}),
    )
    with (
        patch("cw.codex_background.load_effective_config", return_value=config),
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ) as fix_loop_mock,
    ):
        _run(sid=sid, task=task, worktree=tmp_worktree, client=client)
    return fix_loop_mock


@pytest.mark.parametrize(
    ("claim_tier", "drift_check"),
    [(True, True), (False, True), (False, False)],
)
def test_arming_gate_lets_the_other_three_cells_through(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
    claim_tier: bool,
    drift_check: bool,
) -> None:
    """Only claim-tier-on + drift-check-off is refused (#2232)."""
    worktree = make_git_repo(f"wt-bg-arm-{claim_tier}-{drift_check}")
    fix_loop_mock = _run_with_config(
        worktree,
        sid=f"bg-arm-{claim_tier}-{drift_check}",
        lanes=[
            LaneConfig(
                name="trial",
                codex_review_tiers={"claim_suppression": claim_tier},
                disposition_drift_check_enabled=drift_check,
            )
        ],
        config=OrchestratorConfig(codex_claim_suppression_enabled=True),
    )

    fix_loop_mock.assert_called_once()
    kwargs = fix_loop_mock.call_args.kwargs
    assert kwargs["claim_tier_enabled"] is claim_tier
    assert kwargs["disposition_drift_check_enabled"] is drift_check


def test_arming_the_claim_tier_with_the_drift_check_off_is_refused(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """#2232: drift-checking is the claim tier's arming precondition.

    The refusal reaches the operator through the daemon thread's existing
    broad ``except Exception`` — session COMPLETED/blocked with
    ``UNEXPECTED_ERROR``, task handed back to PENDING with backoff — the exact
    contract ``test_run_codex_review_and_complete_exception_path`` already
    pins for any exception raised inside that ``try``. Nothing new is plumbed;
    the validator only has to raise.
    """
    worktree = make_git_repo("wt-bg-arm-refused")
    add_ticket(
        TicketTask(
            ticket_id="T-arm",
            client="test",
            stage=Stage.REVIEW,
            status=QueueItemStatus.RUNNING,
            session_id="bg-arm-refused",
        )
    )
    fix_loop_mock = _run_with_config(
        worktree,
        sid="bg-arm-refused",
        lanes=[
            LaneConfig(
                name="trial",
                codex_review_tiers={"claim_suppression": True},
                disposition_drift_check_enabled=False,
            )
        ],
        config=OrchestratorConfig(codex_claim_suppression_enabled=True),
    )

    # The review never ran: the refusal fires before the fix loop is entered.
    fix_loop_mock.assert_not_called()
    session = load_state().sessions[0]
    assert session.status is SessionStatus.COMPLETED
    persisted = AutoDevResult.model_validate(session.last_result)
    assert persisted.blocker is not None
    assert persisted.blocker.reason == UNEXPECTED_ERROR
    stored = load_dev_queue().tasks[0]
    assert stored.status is QueueItemStatus.PENDING
    assert stored.spawn_error_count == 1


def test_the_arming_refusal_message_names_both_settings_and_the_fix(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The message IS the operator-facing surface, via ``_log.exception``."""
    import logging

    worktree = make_git_repo("wt-bg-arm-message")
    with caplog.at_level(logging.ERROR, logger="cw.codex_background"):
        _run_with_config(
            worktree,
            sid="bg-arm-message",
            lanes=[
                LaneConfig(
                    name="trial",
                    codex_review_tiers={"claim_suppression": True},
                    disposition_drift_check_enabled=False,
                )
            ],
            config=OrchestratorConfig(codex_claim_suppression_enabled=True),
        )

    logged = "\n".join(
        record.getMessage()
        + ("" if record.exc_info is None else str(record.exc_info[1]))
        for record in caplog.records
    )
    assert "disposition_drift_check_enabled" in logged
    assert "codex_claim_suppression_enabled" in logged


# ---------------------------------------------------------------------------
# _sync_finding_dispositions_to_running_task (#1838)
# ---------------------------------------------------------------------------


def _disposition(**overrides: object) -> FindingDisposition:
    """A record with the full provenance set the reader requires (#2210).

    ``summary`` defaults to the one every ``_ledger_entry`` key below is minted
    from, so the record's key binds to it.
    """
    payload: dict[str, object] = {
        "outcome": "REJECTED",
        "rationale": "settled by the operator",
        "recorded_at": "2026-08-16T00:00:00Z",
        "actor": "mattwwarren",
        "reviewed_sha": "abc1234",
        "summary": "Bug here",
    }
    payload.update(overrides)
    return FindingDisposition.model_validate(payload)


def _ledger_entry(
    file: str = "src/cw/foo.py", summary: str = "Bug here", **overrides: object
) -> dict[str, FindingDisposition]:
    """A one-entry ledger keyed through the real key function."""
    key = _disposition_key(file, summary)
    assert key is not None
    overrides.setdefault("summary", summary)
    return {key: _disposition(**overrides)}


class TestSyncFindingDispositionsToRunningTask:
    """#1838 R1: the merged ledger is persisted onto the RUNNING queue row.

    Structurally identical to ``_stamp_session_id_on_running_task``'s
    lock/load/find-matching-RUNNING-row/mutate/save shape.
    """

    def _running(self, **overrides: object) -> TicketTask:
        payload: dict[str, object] = {
            "ticket_id": "T-1838",
            "client": "test",
            "stage": Stage.REVIEW,
            "status": QueueItemStatus.RUNNING,
        }
        payload.update(overrides)
        return TicketTask.model_validate(payload)

    def test_merges_entries_onto_the_matching_running_row(self) -> None:
        task = self._running()
        add_ticket(task)
        fresh = _ledger_entry()
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions=fresh,
        )
        stored = load_dev_queue().tasks[0]
        assert stored.finding_dispositions == fresh

    def test_merge_is_additive_and_idempotent(self) -> None:
        old = _ledger_entry("src/cw/old.py", "Old bug")
        task = self._running(finding_dispositions=old)
        add_ticket(task)
        fresh = _ledger_entry()
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions=fresh,
        )
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions=fresh,
        )
        stored = load_dev_queue().tasks[0]
        assert stored.finding_dispositions == {**old, **fresh}

    def test_an_invalid_record_never_replaces_a_valid_row_entry(self) -> None:
        """Validate first, write second (#2210 round 3), at the persistence hop.

        The dev-queue row is the DURABLE ledger. A record that fails provenance
        — here one with a LATER ``recorded_at`` that would win a newest-wins
        merge — must leave the valid entry already on the row exactly as it
        was, even if a caller forgets to filter it out first.
        """
        settled = _ledger_entry(rationale="the settled one")
        task = self._running(finding_dispositions=settled)
        add_ticket(task)
        hijack = _ledger_entry(
            actor="", rationale="hijack", recorded_at="2099-01-01T00:00:00Z"
        )
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions=hijack,
        )
        assert load_dev_queue().tasks[0].finding_dispositions == settled

    def test_an_invalid_record_is_not_persisted_as_a_new_entry(self) -> None:
        task = self._running()
        add_ticket(task)
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions=_ledger_entry(reviewed_sha=""),
        )
        assert load_dev_queue().tasks[0].finding_dispositions == {}

    def test_a_valid_newer_record_replaces_the_row_entry(self) -> None:
        task = self._running(finding_dispositions=_ledger_entry(rationale="old"))
        add_ticket(task)
        newer = _ledger_entry(rationale="new", recorded_at="2026-09-01T00:00:00Z")
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions=newer,
        )
        assert load_dev_queue().tasks[0].finding_dispositions == newer

    def test_no_matching_running_row_is_a_no_op(self) -> None:
        task = self._running(status=QueueItemStatus.PENDING)
        add_ticket(task)
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions=_ledger_entry(),
        )
        assert load_dev_queue().tasks[0].finding_dispositions == {}

    def test_empty_dispositions_is_a_no_op(self) -> None:
        task = self._running()
        add_ticket(task)
        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=task.created_at,
            dispositions={},
        )
        assert load_dev_queue().tasks[0].finding_dispositions == {}

    def test_duplicate_running_rows_only_the_created_at_matched_row_merges(
        self,
    ) -> None:
        """#2219: two RUNNING rows for one (ticket_id, client) -- only the row
        whose ``created_at`` the caller supplied gets the ledger, not the
        first one in the store."""
        earlier = datetime(2026, 1, 1, tzinfo=UTC)
        row_a = self._running(created_at=earlier)
        row_b = self._running(created_at=earlier + timedelta(days=1))
        save_dev_queue(DevQueueStore(tasks=[row_a, row_b]))
        fresh = _ledger_entry()

        _sync_finding_dispositions_to_running_task(
            client_name="test",
            ticket_id="T-1838",
            created_at=row_b.created_at,
            dispositions=fresh,
        )

        stored = {t.created_at: t for t in load_dev_queue().tasks}
        assert stored[row_a.created_at].finding_dispositions == {}
        assert stored[row_b.created_at].finding_dispositions == fresh


# ---------------------------------------------------------------------------
# _stamp_session_id_on_running_task (#1727 R1, #2219)
# ---------------------------------------------------------------------------


class TestStampSessionIdOnRunningTaskDuplicateRunning:
    """#2219: the pre-background session_id stamp lands only on the row whose
    ``created_at`` the spawning task carries, never a RUNNING sibling."""

    def _running(self, **overrides: object) -> TicketTask:
        payload: dict[str, object] = {
            "ticket_id": "T-2219",
            "client": "test",
            "stage": Stage.REVIEW,
            "status": QueueItemStatus.RUNNING,
        }
        payload.update(overrides)
        return TicketTask.model_validate(payload)

    def test_only_the_created_at_matched_row_is_stamped(self) -> None:
        earlier = datetime(2026, 1, 1, tzinfo=UTC)
        row_a = self._running(created_at=earlier, session_id="sess-unrelated")
        row_b = self._running(created_at=earlier + timedelta(days=1))
        save_dev_queue(DevQueueStore(tasks=[row_a, row_b]))

        _stamp_session_id_on_running_task(
            client_name="test",
            ticket_id="T-2219",
            session_id="sess-b",
            created_at=row_b.created_at,
        )

        stored = {t.created_at: t for t in load_dev_queue().tasks}
        assert stored[row_a.created_at].session_id == "sess-unrelated"
        assert stored[row_b.created_at].session_id == "sess-b"

    def test_single_running_row_is_stamped(self) -> None:
        task = self._running()
        add_ticket(task)

        _stamp_session_id_on_running_task(
            client_name="test",
            ticket_id="T-2219",
            session_id="sess-only",
            created_at=task.created_at,
        )

        assert load_dev_queue().tasks[0].session_id == "sess-only"


# ---------------------------------------------------------------------------
# #2354: review-exit guard — never report clean while HEAD is not on origin
# ---------------------------------------------------------------------------


def _clean_result(
    worktree: Path, ticket_id: str, *, sha: str = "sha-clean"
) -> tuple[AutoDevResult, ReviewVerdict]:
    """A real stage_complete result + verdict, as a converged fix loop returns.

    ``scope_hint="small"`` (#2767) gives the clean tail a tier source when the
    worktree cannot be measured (the detached-HEAD case); without one it would
    block as ``scope_tier_unresolvable``.
    """
    result, verdict = synthesize_codex_review_result(
        task=TicketTask(
            ticket_id=ticket_id, client="test", stage=Stage.REVIEW, scope_hint="small"
        ),
        worktree=worktree,
        documents=[_make_reviewer_doc(reviewer_role="Code Quality Reviewer")],
        failures=[],
        diff=_make_diff("def broken():", files={"new.py": [1]}),
        reviewed_sha=sha,
        session_id="s-guard",
        default_branch="main",
        fix_loop_enabled=True,
    )
    assert result.blocker is None
    assert verdict is not None
    return result, verdict


def _run_guarded(
    worktree: Path,
    *,
    sid: str,
    returned: tuple[AutoDevResult, ReviewVerdict | None],
    fix_loop_enabled: bool = True,
    client: ClientConfig | None = None,
    wall_clock_budget_seconds: int | None = None,
) -> tuple[AutoDevResult, MagicMock]:
    """Run the review unit with the fix loop mocked to return *returned*.

    Returns the persisted result and the ``_post_daemon_verdict_comment`` mock.
    """
    _seed_session(sid)
    task = TicketTask(
        ticket_id=returned[0].ticket_id, client="test", stage=Stage.REVIEW
    )
    with (
        patch(
            "cw.codex_background.load_effective_config",
            return_value=OrchestratorConfig(
                default_codex_fix_loop_enabled=fix_loop_enabled
            ),
        ),
        patch("cw.codex_background.run_review_with_fix_loop", return_value=returned),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run(
            sid=sid,
            task=task,
            worktree=worktree,
            client=client or _client(worktree),
            wall_clock_budget_seconds=wall_clock_budget_seconds,
        )
    persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    return persisted, post_mock


def test_run_codex_review_and_complete_self_heals_unpushed_head_before_clean_report(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, origin = make_git_repo_with_origin("wt-bg-guard-heal")
    commit_tracked_file(worktree, "late.py")
    local_sha = git_in(worktree, "rev-parse", "HEAD")
    returned = _clean_result(worktree, "T-heal")

    persisted, post_mock = _run_guarded(worktree, sid="bg-heal", returned=returned)

    assert git_in(origin, "rev-parse", "refs/heads/feature") == local_sha
    assert _minus_stage_facts(persisted, returned[0]) == returned[0]
    post_mock.assert_called_once()


def test_run_codex_review_and_complete_parks_when_self_heal_push_fails(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-guard-park")
    commit_tracked_file(worktree, "late.py")
    local_sha = git_in(worktree, "rev-parse", "HEAD")
    git_in(worktree, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    returned = _clean_result(worktree, "T-park")

    with (
        patch("cw.codex_background.render_verdict_comment") as render_mock,
        patch("cw.codex_background._persist_structured_review_verdict") as json_mock,
    ):
        persisted, post_mock = _run_guarded(worktree, sid="bg-park", returned=returned)

    assert persisted.status == "blocked"
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_UNPUSHED_AT_EXIT
    assert f"local HEAD={local_sha}" in persisted.blocker.details
    assert "not on origin/feature" in persisted.blocker.details
    assert "(origin=None)" in persisted.blocker.details
    assert persisted.blocker.retry_eligible is True
    # verdict was dropped: no all-clear verdict is rendered or persisted, and
    # the only comment posted is the park's own details.
    render_mock.assert_not_called()
    json_mock.assert_not_called()
    post_mock.assert_called_once()
    assert post_mock.call_args.args[1] == persisted.blocker.details


def test_run_codex_review_and_complete_guard_skipped_when_fix_loop_disabled(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-guard-off")
    commit_tracked_file(worktree, "late.py")
    returned = _clean_result(worktree, "T-off")

    with (
        patch("cw.codex_background.remote_branch_tip") as tip_mock,
        patch("cw.codex_background.push_and_verify_head") as push_mock,
    ):
        persisted, _ = _run_guarded(
            worktree, sid="bg-off", returned=returned, fix_loop_enabled=False
        )

    tip_mock.assert_not_called()
    push_mock.assert_not_called()
    assert _minus_stage_facts(persisted, returned[0]) == returned[0]


def test_run_codex_review_and_complete_guard_skipped_on_blocked_result(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-guard-blocked")
    commit_tracked_file(worktree, "late.py")
    blocked = make_blocked(
        ticket_id="T-blocked",
        worktree=worktree,
        reason=CODEX_MUST_FIX_FINDINGS,
        stage_reached="stage3_review",
    )

    with (
        patch("cw.codex_background.remote_branch_tip") as tip_mock,
        patch("cw.codex_background.push_and_verify_head") as push_mock,
    ):
        persisted, _ = _run_guarded(
            worktree, sid="bg-blocked", returned=(blocked, None)
        )

    tip_mock.assert_not_called()
    push_mock.assert_not_called()
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS


def test_run_codex_review_and_complete_guard_skipped_on_dirty_uncommitted_only(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    """Dirty-but-pushed stays on the dirty_worktree park path, not this guard."""
    worktree, origin = make_git_repo_with_origin("wt-bg-guard-dirty")
    (worktree / "feature.py").write_text("uncommitted = 2\n", encoding="utf-8")
    (worktree / "untracked.py").write_text("u = 1\n", encoding="utf-8")
    head = git_in(worktree, "rev-parse", "HEAD")
    assert git_in(origin, "rev-parse", "refs/heads/feature") == head
    returned = _clean_result(worktree, "T-dirty")

    with patch("cw.codex_background.push_and_verify_head") as push_mock:
        persisted, _ = _run_guarded(worktree, sid="bg-dirty", returned=returned)

    push_mock.assert_not_called()
    assert _minus_stage_facts(persisted, returned[0]) == returned[0]


def test_run_codex_review_and_complete_guard_skipped_on_detached_head(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    """No checked-out branch means nothing to compare against origin."""
    worktree, _origin = make_git_repo_with_origin("wt-bg-guard-detached")
    commit_tracked_file(worktree, "late.py")
    git_in(worktree, "checkout", "--detach", "HEAD")
    returned = _clean_result(worktree, "T-detached")

    with (
        patch("cw.codex_background.remote_branch_tip") as tip_mock,
        patch("cw.codex_background.push_and_verify_head") as push_mock,
    ):
        persisted, _ = _run_guarded(worktree, sid="bg-detached", returned=returned)

    tip_mock.assert_not_called()
    push_mock.assert_not_called()
    assert _minus_stage_facts(persisted, returned[0]) == returned[0]


# ---------------------------------------------------------------------------
# #2633: codex_fix_loop_stall_cycles (global + lane override)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lanes", "task_lane", "global_cycles", "expected"),
    [
        # The case the override exists for: one lane keeps the old tolerance.
        ([LaneConfig(name="trial", codex_fix_loop_stall_cycles=2)], "trial", 1, 2),
        ([LaneConfig(name="trial", codex_fix_loop_stall_cycles=1)], "trial", 3, 1),
        ([LaneConfig(name="trial")], "trial", 3, 3),
        ([LaneConfig(name="other", codex_fix_loop_stall_cycles=4)], "trial", 1, 1),
    ],
)
def test_resolve_codex_fix_loop_stall_cycles_table(
    lanes: list[LaneConfig], task_lane: str, global_cycles: int, expected: int
) -> None:
    config = OrchestratorConfig(codex_fix_loop_stall_cycles=global_cycles)
    resolved = _resolve_codex_fix_loop_stall_cycles(
        _claim_client(*lanes), _claim_task(task_lane), config
    )
    assert resolved == expected


def test_fix_loop_receives_configured_stall_cycles(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    fix_loop_mock = _run_with_config(
        make_git_repo("wt-bg-stall"),
        sid="bg-stall",
        lanes=[LaneConfig(name="trial", codex_fix_loop_stall_cycles=2)],
        config=OrchestratorConfig(),
    )

    assert fix_loop_mock.call_args.kwargs["stall_cycles"] == 2


def test_fix_loop_receives_the_clients_tolerated_worktree_paths(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    """#3693: the ``partial`` binding carries the client's list to the loop."""
    fix_loop_mock = _run_with_config(
        make_git_repo("wt-bg-tolerated"),
        sid="bg-tolerated",
        lanes=[],
        config=OrchestratorConfig(),
        review=ReviewConfig(tolerated_worktree_paths=[".codex/config.toml"]),
    )

    assert fix_loop_mock.call_args.kwargs["tolerated"] == frozenset(
        {".codex/config.toml"}
    )


def test_fix_loop_receives_no_tolerated_paths_by_default(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    fix_loop_mock = _run_with_config(
        make_git_repo("wt-bg-tolerated-none"),
        sid="bg-tolerated-none",
        lanes=[],
        config=OrchestratorConfig(),
    )

    assert fix_loop_mock.call_args.kwargs["tolerated"] == frozenset()


def test_new_knob_defaults_match_fix_loop_constants() -> None:
    config = OrchestratorConfig()

    assert config.codex_fix_loop_stall_cycles == _DIVERGENCE_STALL_CYCLES
    assert config.codex_fix_loop_growth_budget_lines == DEFAULT_GROWTH_BUDGET_LINES
    assert (
        config.codex_fix_loop_cumulative_growth_budget_lines
        == DEFAULT_CUMULATIVE_GROWTH_BUDGET_LINES
    )


# ---------------------------------------------------------------------------
# #2633: growth budget, growth-guard switch (global + lane) and operator login
# ---------------------------------------------------------------------------


def _login_mock() -> MagicMock:
    login = _binding.resolve_operator_login
    assert isinstance(login, MagicMock)
    return login


def test_fix_loop_receives_budget_switch_and_login(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    fix_loop_mock = _run_with_config(
        make_git_repo("wt-bg-guards"),
        sid="bg-guards",
        lanes=[
            LaneConfig(
                name="trial",
                codex_fix_loop_enabled=True,
                codex_fix_loop_stall_cycles=2,
                codex_fix_loop_growth_guard_enabled=False,
            )
        ],
        config=OrchestratorConfig(
            codex_fix_loop_growth_budget_lines=25,
            codex_fix_loop_cumulative_growth_budget_lines=70,
        ),
    )

    kwargs = fix_loop_mock.call_args.kwargs
    assert kwargs["stall_cycles"] == 2
    assert kwargs["growth_budget_lines"] == 25
    assert kwargs["cumulative_growth_budget_lines"] == 70
    assert kwargs["growth_guard_enabled"] is False
    assert kwargs["snapshots"].operator_login == "operator-login"
    assert _login_mock().call_count == 1


@pytest.mark.parametrize(
    ("tracker", "github"), [("github-issues", True), ("linear", False), (None, False)]
)
def test_fix_loop_receives_a_context_for_the_clients_tracker(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
    tracker: str | None,
    github: bool,
) -> None:
    """#3712: one row-reading context per run; GitHub is the exact tracker test."""
    worktree = make_git_repo("wt-bg-ctx")
    if tracker is not None:
        _write_tracker_config(worktree, tracker)

    fix_loop_mock = _run_with_config(
        worktree,
        sid="bg-ctx",
        lanes=[LaneConfig(name="trial", codex_fix_loop_enabled=True)],
        config=OrchestratorConfig(),
    )

    assert fix_loop_mock.call_args.kwargs["snapshots"].github is github


def test_disabled_fix_loop_does_not_resolve_operator_login(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    fix_loop_mock = _run_with_config(
        make_git_repo("wt-bg-nologin"),
        sid="bg-nologin",
        lanes=[LaneConfig(name="trial", codex_fix_loop_enabled=False)],
        config=OrchestratorConfig(),
    )

    snapshots = fix_loop_mock.call_args.kwargs["snapshots"]
    assert snapshots.operator_login is None
    assert snapshots.resolve is not read_for_stage
    _login_mock().assert_not_called()


@pytest.mark.parametrize(
    ("lanes", "task_lane", "global_enabled", "expected"),
    [
        (
            [LaneConfig(name="trial", codex_fix_loop_growth_guard_enabled=False)],
            "trial",
            True,
            False,
        ),
        (
            [LaneConfig(name="trial", codex_fix_loop_growth_guard_enabled=True)],
            "trial",
            False,
            True,
        ),
        ([LaneConfig(name="trial")], "trial", False, False),
        (
            [LaneConfig(name="other", codex_fix_loop_growth_guard_enabled=False)],
            "trial",
            True,
            True,
        ),
    ],
)
def test_resolve_codex_fix_loop_growth_guard_enabled_table(
    lanes: list[LaneConfig], task_lane: str, global_enabled: bool, expected: bool
) -> None:
    config = OrchestratorConfig(codex_fix_loop_growth_guard_enabled=global_enabled)

    resolved = _resolve_codex_fix_loop_growth_guard_enabled(
        _claim_client(*lanes), _claim_task(task_lane), config
    )

    assert resolved is expected


# ---------------------------------------------------------------------------
# #2791: the clean-mode gate wiring (_review_and_confirm)
# ---------------------------------------------------------------------------


@pytest.fixture
def claude_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """``claude`` resolves on PATH without a real binary being reached."""
    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")


def _clean_client(worktree: Path) -> ClientConfig:
    return ClientConfig(
        name="test",
        workspace_path=worktree,
        default_branch="main",
        review=ReviewConfig(convergence="clean"),
    )


def _claude_clean(role: str) -> ClaudeRunResult:
    return ClaudeRunResult(0, review_envelope(_doc_json(role=role)), "")


def _claude_must_fix(role: str) -> ClaudeRunResult:
    finding = _finding_payload(
        severity="MUST_FIX",
        file="feature.py",
        line_start=1,
        line_end=1,
        summary="feature constant is wrong",
        evidence="x = 1",
    )
    return ClaudeRunResult(
        0, review_envelope(_doc_json(role=role, findings=[finding])), ""
    )


def _patch_claude(
    respond: Callable[[str], ClaudeRunResult],
    side_effect: Callable[[Path], None] | None = None,
) -> tuple[RoleAwareClaudeRunner, object]:
    runner = RoleAwareClaudeRunner(respond, side_effect=side_effect)
    return runner, patch("cw.codex_background.RealClaudeRunner", return_value=runner)


def _awaiting_ledger_at_head(worktree: Path, ticket_id: str) -> None:
    head = git_in(worktree, "rev-parse", "HEAD")
    ledger = fresh_ledger(
        confirm=None,
        loop_backend="codex",
        ticket_id=ticket_id,
        fork_point=git_in(worktree, "merge-base", "origin/main", "HEAD"),
    )
    ledger, report = record(ledger, sha=head, backend="codex")
    assert report.decision == "confirm_required"
    write_ledger(worktree, ledger)


def test_blocking_client_writes_no_ledger_and_persists_the_codex_result(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-blocking")
    returned = _clean_result(
        worktree, "T-blk", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    runner, claude_patch = _patch_claude(_claude_clean)
    with claude_patch:
        persisted, post_mock = _run_guarded(worktree, sid="bg-blk", returned=returned)
    assert _minus_stage_facts(persisted, returned[0]) == returned[0]
    assert not (worktree / LEDGER_RELATIVE_PATH).exists()
    assert runner.roles == []
    assert post_mock.call_args.args[1].startswith("## Codex Review Verdict")


def test_clean_client_runs_the_gate_once_after_the_guard(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-gate-order")
    returned = _clean_result(
        worktree, "T-order", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    manager = MagicMock()
    with (
        patch(
            "cw.codex_background._refuse_unpushed_clean_exit",
            wraps=codex_background._refuse_unpushed_clean_exit,
        ) as guard_mock,
        patch(
            "cw.codex_background.apply_clean_confirm",
            return_value=CleanConfirmOutcome(
                result=returned[0],
                verdict=returned[1],
                reviewer_label="Codex",
                fix_loop_footer=True,
            ),
        ) as gate_mock,
    ):
        manager.attach_mock(guard_mock, "guard")
        manager.attach_mock(gate_mock, "gate")
        persisted, _ = _run_guarded(
            worktree,
            sid="bg-order",
            returned=returned,
            client=_clean_client(worktree),
        )
    assert [name for name, _args, _kwargs in manager.mock_calls] == ["guard", "gate"]
    assert _minus_stage_facts(persisted, returned[0]) == returned[0]


@pytest.mark.parametrize(
    ("budget", "expected_deadline"),
    [(600, 1600.0), (None, None)],
    ids=["budget", "no-budget"],
)
def test_thread_budget_becomes_one_monotonic_deadline_for_both_gate_calls(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    budget: int | None,
    expected_deadline: float | None,
) -> None:
    """#2791: the budget becomes ``monotonic() + budget`` at both gate calls.

    The pre-loop resume and the post-loop confirm share the review thread's
    single deadline; ``None`` (no wall-clock budget) stays ``None``. The clock
    advances on every ``monotonic()`` reading, so a gate call that recomputed
    its own ``monotonic() + budget`` would see a later deadline than the first
    reading's and fail the equality below.
    """
    worktree, _origin = make_git_repo_with_origin(f"wt-bg-deadline-{budget}")
    returned = _clean_result(
        worktree, "T-deadline", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    clock = MagicMock()
    clock.monotonic.side_effect = itertools.count(1000.0, 10.0)
    with (
        patch("cw.codex_background.time", clock),
        patch(
            "cw.codex_background.resume_pending_confirm", return_value=None
        ) as resume_mock,
        patch(
            "cw.codex_background.apply_clean_confirm",
            return_value=CleanConfirmOutcome(
                result=returned[0],
                verdict=returned[1],
                reviewer_label="Codex",
                fix_loop_footer=True,
            ),
        ) as gate_mock,
    ):
        persisted, _ = _run_guarded(
            worktree,
            sid="bg-deadline",
            returned=returned,
            client=_clean_client(worktree),
            wall_clock_budget_seconds=budget,
        )
    assert resume_mock.call_count == 1
    assert gate_mock.call_count == 1
    assert resume_mock.call_args.kwargs["deadline"] == expected_deadline
    assert gate_mock.call_args.kwargs["deadline"] == expected_deadline
    assert (
        resume_mock.call_args.kwargs["deadline"]
        == gate_mock.call_args.kwargs["deadline"]
    )
    assert _minus_stage_facts(persisted, returned[0]) == returned[0]


def test_pre_loop_resume_runs_only_the_confirm(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-resume")
    _awaiting_ledger_at_head(worktree, "T-resume")
    _seed_session("bg-resume")
    task = TicketTask(ticket_id="T-resume", client="test", stage=Stage.REVIEW)
    runner, claude_patch = _patch_claude(_claude_clean)
    with (
        claude_patch,
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=AssertionError("the codex loop must not run"),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run(
            sid="bg-resume",
            task=task,
            worktree=worktree,
            client=_clean_client(worktree),
        )
    persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    assert runner.roles
    assert persisted.blocker is None
    assert persisted.review.converged is True
    assert "clean_confirm_resumed" in persisted.friction_highlights
    assert post_mock.call_args.args[1].startswith("## Claude Review Verdict")
    assert load_executor_blocked_markers() == {}


def test_clean_client_with_fix_loop_off_self_heals_then_gates(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, origin = make_git_repo_with_origin("wt-bg-clean-heal")
    commit_tracked_file(worktree, "late.py")
    head = git_in(worktree, "rev-parse", "HEAD")
    returned = _clean_result(worktree, "T-cheal", sha=head)
    _runner, claude_patch = _patch_claude(_claude_clean)
    with claude_patch:
        persisted, _ = _run_guarded(
            worktree,
            sid="bg-cheal",
            returned=returned,
            fix_loop_enabled=False,
            client=_clean_client(worktree),
        )
    assert git_in(origin, "rev-parse", "refs/heads/feature") == head
    assert persisted.review.converged is True


def test_clean_client_with_fix_loop_off_parks_unpushed_before_the_gate(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-clean-park")
    commit_tracked_file(worktree, "late.py")
    git_in(worktree, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    returned = _clean_result(
        worktree, "T-cpark", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    runner, claude_patch = _patch_claude(_claude_clean)
    with claude_patch:
        persisted, _ = _run_guarded(
            worktree,
            sid="bg-cpark",
            returned=returned,
            fix_loop_enabled=False,
            client=_clean_client(worktree),
        )
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_UNPUSHED_AT_EXIT
    assert persisted.blocker.retry_eligible is True
    assert runner.roles == []
    assert not (worktree / LEDGER_RELATIVE_PATH).exists()


def test_resumed_confirm_on_an_unpushed_head_parks_and_stays_converged(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-resume-park")
    commit_tracked_file(worktree, "late.py")
    head = git_in(worktree, "rev-parse", "HEAD")
    git_in(worktree, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    _awaiting_ledger_at_head(worktree, "T-rpark")
    task = TicketTask(ticket_id="T-rpark", client="test", stage=Stage.REVIEW)
    client = _clean_client(worktree)
    _runner, claude_patch = _patch_claude(_claude_clean)

    _seed_session("bg-rpark-1")
    with (
        claude_patch,
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=AssertionError("the codex loop must not run"),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run(sid="bg-rpark-1", task=task, worktree=worktree, client=client)
    first = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    assert first.blocker is not None
    assert first.blocker.reason == CODEX_UNPUSHED_AT_EXIT
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert ledger.status == "converged"
    assert ledger.last_clean_sha == head
    rounds = len(ledger.rounds)

    returned = _clean_result(worktree, "T-rpark", sha=head)
    second, _ = _run_guarded(
        worktree, sid="bg-rpark-2", returned=returned, client=client
    )
    assert second.blocker is not None
    assert second.blocker.reason == CODEX_UNPUSHED_AT_EXIT
    again = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert again is not None
    assert again.status == "converged"
    assert len(again.rounds) == rounds


def test_a_bookkeeping_error_persists_the_typed_park(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-ledger-error")
    returned = _clean_result(
        worktree, "T-lerr", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    _runner, claude_patch = _patch_claude(_claude_clean)
    with (
        claude_patch,
        patch("cw.codex_clean_confirm.save_ledger", side_effect=OSError("disk full")),
        patch(
            "cw.codex_background._complete_session_as_unexpected_error"
        ) as unexpected_mock,
        patch("cw.dispatch.claim._revert_claimed_task_to_pending") as revert_mock,
    ):
        persisted, post_mock = _run_guarded(
            worktree,
            sid="bg-lerr",
            returned=returned,
            client=_clean_client(worktree),
        )
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_CONVERGENCE_LEDGER_ERROR
    assert persisted.blocker.retry_eligible is True
    unexpected_mock.assert_not_called()
    revert_mock.assert_not_called()
    assert post_mock.call_args.args[1].startswith("## Codex Review Verdict")


def test_a_claude_must_fix_is_posted_under_a_claude_title(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-claude-mf")
    returned = _clean_result(
        worktree, "T-cmf", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    _runner, claude_patch = _patch_claude(_claude_must_fix)
    with claude_patch:
        persisted, post_mock = _run_guarded(
            worktree,
            sid="bg-cmf",
            returned=returned,
            client=_clean_client(worktree),
        )
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS
    text = post_mock.call_args.args[1]
    assert text.startswith("## Claude Review Verdict")
    assert "Codex Review Verdict" not in text
    # The lane's fix loop is on (the default), but the Claude round never ran
    # it: the typed fix_loop_footer, not the label, selects the single-pass
    # wording over the fix-loop-available one.
    assert "_Single-pass review — fix loop disabled for this lane._" in text
    assert "The fix loop was available" not in text
    envelope = ReviewVerdictEnvelope.model_validate_json(
        (worktree / REVIEW_VERDICT_JSON_RELATIVE_PATH).read_text(encoding="utf-8")
    )
    assert envelope.verdict.blocking is True
    assert envelope.verdict.must_fix[0].summary == "feature constant is wrong"
    assert load_executor_blocked_markers() == {}


def test_a_claude_failure_without_a_verdict_is_filed_as_claude(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-claude-mut")
    returned = _clean_result(
        worktree, "T-cmut", sha=git_in(worktree, "rev-parse", "HEAD")
    )

    def _hook(tree: Path) -> None:
        (tree / "hook.txt").write_text("x\n", encoding="utf-8")

    _runner, claude_patch = _patch_claude(_claude_clean, side_effect=_hook)
    with claude_patch:
        persisted, _ = _run_guarded(
            worktree,
            sid="bg-cmut",
            returned=returned,
            client=_clean_client(worktree),
        )
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_REVIEW_WORKTREE_MUTATED
    artifact = worktree / REVIEW_UNPARSEABLE_ARTIFACT_RELATIVE_PATH
    assert "# Claude review unparseable" in artifact.read_text(encoding="utf-8")


def test_an_outage_blocks_then_the_requeue_converges_without_the_codex_loop(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 2: blocked while Claude is missing, requeueable once restored."""
    worktree, _origin = make_git_repo_with_origin("wt-bg-outage-seq")
    returned = _clean_result(
        worktree, "T-seq", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    client = _clean_client(worktree)
    runner, claude_patch = _patch_claude(_claude_clean)

    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: None)
    with claude_patch:
        first, _ = _run_guarded(
            worktree, sid="bg-seq-1", returned=returned, client=client
        )
    assert first.status == "blocked"
    assert first.blocker is not None
    assert first.blocker.reason == "confirm_backend_unavailable"
    assert first.blocker.retry_eligible is True
    assert load_executor_blocked_markers() == {}
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert ledger.status == "awaiting_confirm"
    assert runner.roles == []

    monkeypatch.setattr("cw.codex_clean_confirm._which_claude", lambda: "/x/claude")
    _seed_session("bg-seq-2")
    task = TicketTask(ticket_id="T-seq", client="test", stage=Stage.REVIEW)
    with (
        claude_patch,
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            side_effect=AssertionError("the codex loop must not run again"),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run(sid="bg-seq-2", task=task, worktree=worktree, client=client)
    second = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    assert second.status != "blocked"
    assert second.blocker is None
    assert second.review.converged is True
    assert runner.roles
    done = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert done is not None
    assert done.status == "converged"
    assert load_executor_blocked_markers() == {}


# ---------------------------------------------------------------------------
# #2807: a dirty Claude confirm re-enters the codex fix loop, seeded
# ---------------------------------------------------------------------------

_CLAUDE_SUMMARY = "feature constant is wrong"


def _reentry_client(
    worktree: Path, *, reentry: bool = True, max_cycles: int | None = None
) -> ClientConfig:
    return ClientConfig(
        name="test",
        workspace_path=worktree,
        default_branch="main",
        review=ReviewConfig(
            convergence="clean", confirm_reentry=reentry, max_cycles=max_cycles
        ),
    )


def _committing_loop(
    worktree: Path, ticket_id: str, *, commit: bool = True
) -> Callable[..., tuple[AutoDevResult, ReviewVerdict]]:
    """A ``run_review_with_fix_loop`` stand-in: a clean codex result at HEAD.

    With *commit*, each call first commits a new tracked file (a fix cycle
    that moved HEAD); the unpushed-HEAD guard then self-heals the push.
    """
    calls = itertools.count(1)

    def _loop(**_kwargs: object) -> tuple[AutoDevResult, ReviewVerdict]:
        if commit:
            commit_tracked_file(worktree, f"fix_{next(calls)}.py")
        return _clean_result(
            worktree, ticket_id, sha=git_in(worktree, "rev-parse", "HEAD")
        )

    return _loop


def _dirty_while(worktree: Path, rounds: int) -> Callable[[str], ClaudeRunResult]:
    """Claude MUST_FIX while the ledger on disk holds <= *rounds* rounds.

    Keyed on the recorded round count, not a call counter, because one
    confirm round calls several reviewer roles.
    """

    def _respond(role: str) -> ClaudeRunResult:
        ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
        recorded = len(ledger.rounds) if ledger is not None else 0
        return _claude_must_fix(role) if recorded <= rounds else _claude_clean(role)

    return _respond


def _always_dirty(role: str) -> ClaudeRunResult:
    return _claude_must_fix(role)


def _run_reentry(
    worktree: Path,
    *,
    sid: str,
    ticket_id: str,
    loop: Callable[..., tuple[AutoDevResult, ReviewVerdict]],
    respond: Callable[[str], ClaudeRunResult],
    client: ClientConfig,
    fix_loop_enabled: bool = True,
    wall_clock_budget_seconds: int | None = None,
) -> tuple[AutoDevResult, MagicMock]:
    """Run the review unit with a side-effect loop and the real gate.

    Returns the persisted result and the ``run_review_with_fix_loop`` mock.
    """
    _seed_session(sid)
    task = TicketTask(ticket_id=ticket_id, client="test", stage=Stage.REVIEW)
    _runner, claude_patch = _patch_claude(respond)
    with (
        claude_patch,
        patch(
            "cw.codex_background.load_effective_config",
            return_value=OrchestratorConfig(
                default_codex_fix_loop_enabled=fix_loop_enabled
            ),
        ),
        patch(
            "cw.codex_background.run_review_with_fix_loop", side_effect=loop
        ) as loop_mock,
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run(
            sid=sid,
            task=task,
            worktree=worktree,
            client=client,
            wall_clock_budget_seconds=wall_clock_budget_seconds,
        )
    persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    return persisted, loop_mock


def _seed_summaries(call: object) -> list[str]:
    kwargs = getattr(call, "kwargs", {})
    return [item.finding.summary for item in kwargs.get("seed_findings", ())]


def _feedback_lines(result: AutoDevResult) -> list[str]:
    return [
        line
        for line in result.friction_highlights
        if line.startswith("claude_confirm_feedback")
    ]


def _reentry_logs(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "cw.codex_background"
        and "claude confirm feedback re-entry" in record.getMessage()
    ]


def test_a_dirty_confirm_reenters_the_loop_seeded_then_converges(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    worktree, origin = make_git_repo_with_origin("wt-bg-reentry")
    with caplog.at_level("INFO", logger="cw.codex_background"):
        persisted, loop_mock = _run_reentry(
            worktree,
            sid="bg-reentry",
            ticket_id="T-re",
            loop=_committing_loop(worktree, "T-re"),
            respond=_dirty_while(worktree, 1),
            client=_reentry_client(worktree),
        )

    assert loop_mock.call_count == 2
    first, second = loop_mock.call_args_list
    assert "seed_findings" not in first.kwargs
    assert _seed_summaries(second) == [_CLAUDE_SUMMARY]
    assert persisted.blocker is None
    assert persisted.review.converged is True
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert [r.kind for r in ledger.rounds] == ["loop", "confirm", "loop", "confirm"]
    assert ledger.fix_cycles_used == 1
    assert ledger.status == "converged"
    # The stand-in loop only commits locally; the unpushed-HEAD guard inside
    # the loop+guard step is what pushed each iteration's fix commit.
    assert git_in(origin, "rev-parse", "refs/heads/feature") == git_in(
        worktree, "rev-parse", "HEAD"
    )
    assert _feedback_lines(persisted) == ["claude_confirm_feedback: round=2 findings=1"]
    (logged,) = _reentry_logs(caplog)
    for fragment in (
        "ticket=T-re",
        "client=test",
        "session=bg-reentry",
        "round=2",
        "findings=1",
        "source=reentry",
    ):
        assert fragment in logged


def _loop_must_not_run(**_kwargs: object) -> tuple[AutoDevResult, ReviewVerdict]:
    msg = "the codex loop must not run on the resumed-confirm path"
    raise AssertionError(msg)


def test_a_dirty_confirm_on_the_resumed_path_still_parks_without_reentry(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pins the documented exception: resume returns before the re-entry loop.

    A ledger ``awaiting_confirm`` at HEAD (a Claude outage, then a requeue)
    runs only the confirm. A dirty confirm there parks as before; the NEXT
    requeue seeds the loop from the persisted verdict (not under test here).
    """
    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-resumed")
    _awaiting_ledger_at_head(worktree, "T-resdirty")
    with caplog.at_level("INFO", logger="cw.codex_background"):
        persisted, loop_mock = _run_reentry(
            worktree,
            sid="bg-reentry-resumed",
            ticket_id="T-resdirty",
            loop=_loop_must_not_run,
            respond=_claude_must_fix,
            client=_reentry_client(worktree),
        )
    loop_mock.assert_not_called()
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS
    assert _feedback_lines(persisted) == []
    assert _reentry_logs(caplog) == []


def test_a_refind_after_a_fix_commit_stops_and_keeps_the_feedback_token(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    """Oscillation: the park is the dirty confirm's, the token still lands."""
    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-osc")
    persisted, loop_mock = _run_reentry(
        worktree,
        sid="bg-reentry-osc",
        ticket_id="T-osc",
        loop=_committing_loop(worktree, "T-osc"),
        respond=_always_dirty,
        client=_reentry_client(worktree),
    )

    assert loop_mock.call_count == 2
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS
    assert "convergence ledger stopped (oscillation)" in persisted.blocker.details
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert (ledger.status, ledger.stop_reason) == ("stopped", "oscillation")
    assert _feedback_lines(persisted) == ["claude_confirm_feedback: round=2 findings=1"]


def test_max_cycles_exhaustion_stops_the_reentry(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    """A same-sha re-find is charged, not oscillation, until max_cycles stops."""
    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-cap")
    persisted, loop_mock = _run_reentry(
        worktree,
        sid="bg-reentry-cap",
        ticket_id="T-cap",
        loop=_committing_loop(worktree, "T-cap", commit=False),
        respond=_always_dirty,
        client=_reentry_client(worktree, max_cycles=1),
    )

    assert loop_mock.call_count == 2
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert (ledger.status, ledger.stop_reason) == ("stopped", "max_cycles")
    assert _feedback_lines(persisted) == ["claude_confirm_feedback: round=2 findings=1"]


def test_the_iteration_backstop_bounds_the_loop_calls(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    """Even feedback that never runs out stops at effective_max_cycles + 1 loops."""
    from cw.codex_confirm_feedback import ConfirmFeedback

    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-backstop")
    client = _reentry_client(worktree, max_cycles=3)
    returned = _clean_result(
        worktree, "T-bs", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    park = make_codex_blocked(
        ticket_id="T-bs", worktree=worktree, reason=CODEX_MUST_FIX_FINDINGS
    )
    rounds = itertools.count(2, 2)

    def _feedback(*_args: object, **_kwargs: object) -> ConfirmFeedback:
        return ConfirmFeedback(round=next(rounds), findings=())

    with (
        patch("cw.codex_background.reenter_feedback", side_effect=_feedback),
        patch(
            "cw.codex_background.apply_clean_confirm",
            return_value=CleanConfirmOutcome(
                result=park,
                verdict=None,
                reviewer_label=CLAUDE_REVIEWER_LABEL,
                fix_loop_footer=False,
            ),
        ),
        patch(
            "cw.codex_background.run_review_with_fix_loop", return_value=returned
        ) as loop_mock,
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _seed_session("bg-bs")
        _run(
            sid="bg-bs",
            task=TicketTask(ticket_id="T-bs", client="test", stage=Stage.REVIEW),
            worktree=worktree,
            client=client,
        )

    assert loop_mock.call_count == client.review.effective_max_cycles + 1
    persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    assert persisted.blocker is not None
    assert len(_feedback_lines(persisted)) == client.review.effective_max_cycles


def test_an_exhausted_wall_clock_budget_refuses_the_reentry(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The thread deadline is shared: under the floor, the old park stands."""
    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-floor")
    thread_clock = MagicMock()
    thread_clock.monotonic.return_value = 1000.0
    gate_clock = MagicMock()
    # Confirm sees 1000.0 (budget left); the re-entry check sees 1590.0 (10s).
    gate_clock.monotonic.side_effect = itertools.chain(
        [1000.0], itertools.repeat(1590.0)
    )
    with (
        patch("cw.codex_background.time", thread_clock),
        patch("cw.codex_clean_confirm.time", gate_clock),
        patch("cw.codex_confirm_feedback.time", gate_clock),
        caplog.at_level("WARNING", logger="cw.codex_confirm_feedback"),
    ):
        persisted, loop_mock = _run_reentry(
            worktree,
            sid="bg-reentry-floor",
            ticket_id="T-floor",
            loop=_committing_loop(worktree, "T-floor"),
            respond=_always_dirty,
            client=_reentry_client(worktree),
            wall_clock_budget_seconds=600,
        )
    assert loop_mock.call_count == 1
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS
    # Refused by the floor (so ``deadline=`` reached ``reenter_feedback``),
    # not for some other reason: the floor warning fired and nothing was fed.
    assert any(
        record.name == "cw.codex_confirm_feedback"
        and "fix-cycle floor" in record.getMessage()
        for record in caplog.records
    )
    assert _feedback_lines(persisted) == []


@pytest.mark.parametrize(
    ("budget", "expected"), [(600, [600, 590]), (None, [None, None])]
)
def test_the_reentered_loop_gets_the_remaining_budget(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
    budget: int | None,
    expected: list[int | None],
) -> None:
    worktree, _origin = make_git_repo_with_origin(f"wt-bg-reentry-budget-{budget}")
    thread_clock = MagicMock()
    # Deadline = 1000 + budget; the re-entry reads 1010, so 590s remain.
    thread_clock.monotonic.side_effect = itertools.count(1000.0, 10.0)
    gate_clock = MagicMock()
    gate_clock.monotonic.return_value = 1000.0
    with (
        patch("cw.codex_background.time", thread_clock),
        patch("cw.codex_clean_confirm.time", gate_clock),
        patch("cw.codex_confirm_feedback.time", gate_clock),
    ):
        _persisted, loop_mock = _run_reentry(
            worktree,
            sid=f"bg-reentry-budget-{budget}",
            ticket_id="T-budget",
            loop=_committing_loop(worktree, "T-budget"),
            respond=_dirty_while(worktree, 1),
            client=_reentry_client(worktree),
            wall_clock_budget_seconds=budget,
        )
    assert [
        call.kwargs["wall_clock_budget_seconds"] for call in loop_mock.call_args_list
    ] == expected


def test_the_opt_out_parks_as_before(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``review.confirm_reentry: false`` restores today's park, byte for byte."""
    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-off")
    with caplog.at_level("INFO", logger="cw.codex_background"):
        persisted, loop_mock = _run_reentry(
            worktree,
            sid="bg-reentry-off",
            ticket_id="T-off",
            loop=_committing_loop(worktree, "T-off"),
            respond=_always_dirty,
            client=_reentry_client(worktree, reentry=False),
        )
    loop_mock.assert_called_once()
    assert "seed_findings" not in loop_mock.call_args.kwargs
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert [r.kind for r in ledger.rounds] == ["loop", "confirm"]
    assert _feedback_lines(persisted) == []
    assert _reentry_logs(caplog) == []


def test_a_disabled_fix_loop_parks_as_before(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-noloop")
    persisted, loop_mock = _run_reentry(
        worktree,
        sid="bg-reentry-noloop",
        ticket_id="T-noloop",
        loop=_committing_loop(worktree, "T-noloop"),
        respond=_always_dirty,
        client=_reentry_client(worktree),
        fix_loop_enabled=False,
    )
    loop_mock.assert_called_once()
    assert "seed_findings" not in loop_mock.call_args.kwargs
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_MUST_FIX_FINDINGS
    assert _feedback_lines(persisted) == []


def _claude_verdict_at_head(worktree: Path) -> ReviewVerdict:
    from tests._review_convergence_helpers import consolidated_verdict

    return consolidated_verdict(
        accepted=[("MUST_FIX", _CLAUDE_SUMMARY)],
        sha=git_in(worktree, "rev-parse", "HEAD"),
    )


def test_a_requeue_after_a_dirty_confirm_seeds_the_first_loop(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-requeue-seed")
    ledger = dirty_confirm_ledger(
        worktree, _claude_verdict_at_head(worktree), ticket_id="T-rq"
    )
    confirm_round = ledger.rounds[-1].round
    with caplog.at_level("INFO", logger="cw.codex_background"):
        persisted, loop_mock = _run_reentry(
            worktree,
            sid="bg-requeue-seed",
            ticket_id="T-rq",
            loop=_committing_loop(worktree, "T-rq"),
            respond=_claude_clean,
            client=_reentry_client(worktree),
        )
    loop_mock.assert_called_once()
    assert _seed_summaries(loop_mock.call_args) == [_CLAUDE_SUMMARY]
    assert persisted.blocker is None
    assert persisted.review.converged is True
    assert _feedback_lines(persisted) == [
        f"claude_confirm_feedback: round={confirm_round} findings=1"
    ]
    (logged,) = _reentry_logs(caplog)
    assert "source=requeue" in logged
    assert "session=bg-requeue-seed" in logged


def test_a_requeue_with_the_opt_out_runs_an_unseeded_loop(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-requeue-off")
    dirty_confirm_ledger(worktree, _claude_verdict_at_head(worktree), ticket_id="T-rqo")
    persisted, loop_mock = _run_reentry(
        worktree,
        sid="bg-requeue-off",
        ticket_id="T-rqo",
        loop=_committing_loop(worktree, "T-rqo"),
        respond=_claude_clean,
        client=_reentry_client(worktree, reentry=False),
    )
    loop_mock.assert_called_once()
    assert "seed_findings" not in loop_mock.call_args.kwargs
    assert _feedback_lines(persisted) == []


def test_a_seeded_loop_that_parks_does_not_reenter(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    """A park that records no new round cannot re-trigger the consumed round."""
    worktree, _origin = make_git_repo_with_origin("wt-bg-requeue-park")
    ledger = dirty_confirm_ledger(
        worktree, _claude_verdict_at_head(worktree), ticket_id="T-rqp"
    )
    returned = _clean_result(
        worktree, "T-rqp", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    park = make_codex_blocked(
        ticket_id="T-rqp", worktree=worktree, reason=CODEX_MUST_FIX_FINDINGS
    )
    with (
        patch(
            "cw.codex_background.load_effective_config",
            return_value=OrchestratorConfig(default_codex_fix_loop_enabled=True),
        ),
        patch(
            "cw.codex_background.apply_clean_confirm",
            return_value=CleanConfirmOutcome(
                result=park,
                verdict=None,
                reviewer_label=CLAUDE_REVIEWER_LABEL,
                fix_loop_footer=False,
            ),
        ),
        patch(
            "cw.codex_background.run_review_with_fix_loop", return_value=returned
        ) as loop_mock,
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _seed_session("bg-rqp")
        _run(
            sid="bg-rqp",
            task=TicketTask(ticket_id="T-rqp", client="test", stage=Stage.REVIEW),
            worktree=worktree,
            client=_reentry_client(worktree),
        )
    loop_mock.assert_called_once()
    persisted = AutoDevResult.model_validate(load_state().sessions[0].last_result)
    assert _feedback_lines(persisted) == [
        f"claude_confirm_feedback: round={ledger.rounds[-1].round} findings=1"
    ]


def test_a_blocking_client_makes_one_unseeded_loop_call_and_reads_no_ledger(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-reentry-blocking")
    with patch("cw.codex_confirm_feedback.load_ledger") as ledger_mock:
        persisted, loop_mock = _run_reentry(
            worktree,
            sid="bg-reentry-blocking",
            ticket_id="T-blkre",
            loop=_committing_loop(worktree, "T-blkre"),
            respond=_always_dirty,
            client=_client(worktree),
        )
    loop_mock.assert_called_once()
    # #2816: no seeds, no cycle observer, no run-wide growth anchor.
    passed = set(loop_mock.call_args.kwargs)
    assert not passed & {"seed_findings", "cycle_observer", "run_growth"}
    ledger_mock.assert_not_called()
    assert not (worktree / LEDGER_RELATIVE_PATH).exists()
    assert persisted.blocker is None
    assert _feedback_lines(persisted) == []


# ---------------------------------------------------------------------------
# #2816: every codex fix-loop cycle is a clean-mode ledger round
# ---------------------------------------------------------------------------


def test_clean_mode_passes_an_observer_and_one_run_growth_to_every_iteration(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-observer")
    _persisted, loop_mock = _run_reentry(
        worktree,
        sid="bg-observer",
        ticket_id="T-obs",
        loop=_committing_loop(worktree, "T-obs"),
        respond=_dirty_while(worktree, 1),
        client=_reentry_client(worktree),
    )

    first, second = loop_mock.call_args_list
    assert isinstance(first.kwargs["cycle_observer"], LoopRoundRecorder)
    assert isinstance(second.kwargs["cycle_observer"], LoopRoundRecorder)
    assert first.kwargs["cycle_observer"] is not second.kwargs["cycle_observer"]
    assert isinstance(first.kwargs["run_growth"], RunGrowth)
    assert first.kwargs["run_growth"] is second.kwargs["run_growth"]


def test_clean_mode_hands_the_confirm_seeds_to_the_second_iterations_recorder(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-seed-keys")
    _persisted, loop_mock = _run_reentry(
        worktree,
        sid="bg-seed-keys",
        ticket_id="T-seedkeys",
        loop=_committing_loop(worktree, "T-seedkeys"),
        respond=_dirty_while(worktree, 1),
        client=_reentry_client(worktree),
    )

    first, second = loop_mock.call_args_list
    # The finding the dirty Claude confirm round returned (`_claude_must_fix`),
    # keyed independently of the recorder under test.
    confirm_finding = _make_finding(file="feature.py", summary=_CLAUDE_SUMMARY)
    expected = frozenset({_open_finding_key(confirm_finding)})
    assert expected
    # No seeds on the first loop; the seeds the second loop was handed are the
    # confirm round's finding, and its recorder excludes exactly those keys.
    assert "seed_findings" not in first.kwargs
    assert first.kwargs["cycle_observer"].seed_keys == frozenset()
    seeds = second.kwargs["seed_findings"]
    assert [item.finding.summary for item in seeds] == [_CLAUDE_SUMMARY]
    assert second.kwargs["cycle_observer"].seed_keys == expected


def _stopping_loop(
    worktree: Path, ticket_id: str
) -> Callable[..., tuple[AutoDevResult, ReviewVerdict]]:
    """A stand-in loop that drives its observer to an oscillation stop.

    Records a dirty cycle 0 at HEAD, commits a fix, re-raises the same
    finding at the new HEAD, then parks on the stop exactly as the driver's
    ``_park_survivors`` would (reason, details, retry eligibility).
    """

    def _loop(**kwargs: object) -> tuple[AutoDevResult, ReviewVerdict]:
        observer = kwargs["cycle_observer"]
        assert isinstance(observer, LoopRoundRecorder)
        finding = AcceptedFinding(
            finding=_make_finding(file="feature.py", summary="recurring defect"),
            reviewers=["Code Quality Reviewer"],
        )
        open_findings = {_open_finding_key(finding.finding): finding}
        head = git_in(worktree, "rev-parse", "HEAD")
        cycle0 = _loop_verdict(finding, reviewed_sha=head)
        assert observer.record(CycleRound(0, cycle0, open_findings)) is None
        commit_tracked_file(worktree, "fix_1.py")
        cycle1 = _loop_verdict(
            finding, reviewed_sha=git_in(worktree, "rev-parse", "HEAD")
        )
        stop = observer.record(CycleRound(1, cycle1, open_findings))
        assert stop is not None
        blocked = make_codex_blocked(
            ticket_id=ticket_id,
            worktree=worktree,
            reason=stop.reason,
            details=stop.details,
            retry_eligible=stop.retry_eligible,
        )
        return blocked, cycle1

    return _loop


def test_a_recorder_stop_parks_review_not_converging_without_reentry(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    claude_on_path: None,
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-observer-stop")
    with patch(
        "cw.codex_background.render_verdict_comment",
        wraps=codex_background.render_verdict_comment,
    ) as render_mock:
        persisted, loop_mock = _run_reentry(
            worktree,
            sid="bg-observer-stop",
            ticket_id="T-1",
            loop=_stopping_loop(worktree, "T-1"),
            respond=_always_dirty,
            client=_reentry_client(worktree),
        )

    loop_mock.assert_called_once()
    assert persisted.blocker is not None
    assert persisted.blocker.reason == "review_not_converging"
    assert "convergence ledger stopped (oscillation)" in persisted.blocker.details
    assert (
        "codex_loop_round_stop: decision=stop_not_converging round=2"
        in persisted.friction_highlights
    )
    assert render_mock.call_args.kwargs["reviewer_label"] == CODEX_REVIEWER_LABEL
    ledger = load_ledger(worktree / LEDGER_RELATIVE_PATH)
    assert ledger is not None
    assert [r.kind for r in ledger.rounds] == ["loop", "loop"]
    assert ledger.stop_reason == "oscillation"


# ---------------------------------------------------------------------------
# RFC 0018 S3 (#3055): the two codex review signals at the run level
# ---------------------------------------------------------------------------


def _signal_events(event_type: OrchestratorEventType) -> list[OrchestratorEvent]:
    return list(read_events(consumer="test-3055-bg", event_types=[event_type]))


def _verdict_run(
    worktree: Path, sid: str, *, patch_post: bool = True, rendered: str = "r"
) -> MagicMock | None:
    """Run one verdict-present review; return the post mock (``None`` when the
    real ``_post_daemon_verdict_comment`` ran). *rendered* is the verdict text: an
    identical retry dedups."""
    _seed_session(sid)
    task = TicketTask(ticket_id="T-3055", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-3055",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    verdict = consolidate_verdict(
        [_make_reviewer_doc(_make_finding(severity="MUST_FIX"))],
        _make_diff(),
        reviewed_sha="deadbeef",
    )

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch(
                "cw.codex_background.run_review_with_fix_loop",
                return_value=(result, verdict),
            )
        )
        stack.enter_context(
            patch("cw.codex_background.render_verdict_comment", return_value=rendered)
        )
        post_mock = (
            stack.enter_context(
                patch("cw.codex_background._post_daemon_verdict_comment")
            )
            if patch_post
            else None
        )
        _run(sid=sid, task=task, worktree=worktree, client=_client(worktree))
    return post_mock


def test_verdict_post_passes_the_signal_identity(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    worktree = make_git_repo("wt-3055-verdict")

    post_mock = _verdict_run(worktree, "bg-3055-v")

    assert post_mock is not None
    kwargs = post_mock.call_args.kwargs
    assert kwargs["client"].name == "test"
    assert kwargs["session_id"] == "bg-3055-v"
    assert kwargs["kind"] == "verdict"
    assert kwargs["reviewed_sha"] == "deadbeef"


def test_unparseable_post_passes_the_hoisted_head_sha(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path]
) -> None:
    worktree = make_git_repo("wt-3055-unparseable")
    head = git_in(worktree, "rev-parse", "HEAD")
    _seed_session("bg-3055-u")
    task = TicketTask(ticket_id="T-3055u", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-3055u",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )

    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, None),
        ),
        patch("cw.codex_background._post_daemon_verdict_comment") as post_mock,
    ):
        _run(sid="bg-3055-u", task=task, worktree=worktree, client=_client(worktree))

    kwargs = post_mock.call_args.kwargs
    assert kwargs["kind"] == "unparseable"
    assert kwargs["reviewed_sha"] == head
    assert kwargs["session_id"] == "bg-3055-u"
    assert kwargs["client"].name == "test"
    stamp = (worktree / REVIEW_UNPARSEABLE_ARTIFACT_RELATIVE_PATH).read_text(
        encoding="utf-8"
    )
    assert f"reviewed_sha={head}" in stamp


@pytest.mark.parametrize("tracker", ["linear", "github-issues", None])
def test_a_review_never_emits_the_retired_undelivered_event(
    tmp_config_dir: Path, make_git_repo: Callable[[str], Path], tracker: str | None
) -> None:
    """#3712: a non-GitHub review reads the snapshot now, so the retired
    ``review.operator_context_undelivered`` is recorded on no tracker."""
    worktree = make_git_repo("wt-3712-retired")
    if tracker is not None:
        _write_tracker_config(worktree, tracker)

    _verdict_run(worktree, "bg-3712-retired")

    assert (
        _signal_events(OrchestratorEventType.REVIEW_OPERATOR_CONTEXT_UNDELIVERED) == []
    )


def test_enqueue_fault_never_reverts_a_persisted_review(
    tmp_config_dir: Path,
    make_git_repo: Callable[[str], Path],
) -> None:
    """#3707: a raising enqueue is swallowed inside the real
    _post_daemon_verdict_comment, so it never reaches the run's broad
    ``except`` (which would revert the claimed row and overwrite the result)."""
    worktree = make_git_repo("wt-bg-turn-fault")
    _write_tracker_config(worktree, "linear")
    _seed_session("bg-turn-fault")
    add_ticket(
        TicketTask(
            ticket_id="GEN-5",
            client="test",
            stage=Stage.REVIEW,
            status=QueueItemStatus.RUNNING,
            session_id="bg-turn-fault",
        )
    )
    task = TicketTask(ticket_id="GEN-5", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="GEN-5",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    verdict = consolidate_verdict(
        [_make_reviewer_doc(_make_finding(severity="MUST_FIX"))],
        _make_diff(),
        reviewed_sha="deadbeef",
    )
    events: list[object] = []
    with (
        patch(
            "cw.codex_background.run_review_with_fix_loop",
            return_value=(result, verdict),
        ),
        patch("cw.codex_background.render_verdict_comment", return_value="rendered"),
        patch(
            "cw.outbox_producer.enqueue",
            side_effect=OSError("outbox boom"),
        ) as enqueue_mock,
        patch(
            "cw.codex_background._record_orchestrator_event",
            side_effect=lambda *args, **_kw: events.append(args[0]),
        ),
        patch("cw.codex_background._complete_session_as_unexpected_error") as err_mock,
        patch(
            "cw.codex_background.revert_claimed_row_after_unexpected_error"
        ) as revert_mock,
    ):
        _run(
            sid="bg-turn-fault", task=task, worktree=worktree, client=_client(worktree)
        )

    enqueue_mock.assert_called_once()
    (skipped,) = _signal_events(OrchestratorEventType.REVIEW_VERDICT_COMMENT_SKIPPED)
    assert skipped.payload["reason"] == "outbox_enqueue_failed"
    err_mock.assert_not_called()
    revert_mock.assert_not_called()
    assert events == [OrchestratorEventType.SESSION_COMPLETED]
    session = load_state().sessions[0]
    assert session.status is SessionStatus.COMPLETED
    persisted = AutoDevResult.model_validate(session.last_result)
    assert persisted.blocker is not None
    assert persisted.blocker.reason == CODEX_REVIEW_UNPARSEABLE
    stored = load_dev_queue().tasks[0]
    assert stored.status is QueueItemStatus.RUNNING
    assert stored.spawn_error_count == 0


# ---------------------------------------------------------------------------
# #3056: stage facts are stamped once, between the review and the door
# ---------------------------------------------------------------------------

_FIX_COMMIT_SUBJECT = "fix(review): codex fix cycle 1 — tidy"
_GATES_NONE_FRICTION = "codex_fix_gates_none_detected"


def _fix_commit(worktree: Path) -> str:
    (worktree / "fix.py").write_text("x = 1\n", encoding="utf-8")
    git_in(worktree, "add", "fix.py")
    git_in(worktree, "commit", "-m", _FIX_COMMIT_SUBJECT)
    return git_in(worktree, "rev-parse", "HEAD")


def _persisted_after_run(
    worktree: Path, sid: str, task: TicketTask, **patches: object
) -> dict[str, object]:
    _seed_session(sid)
    result = make_blocked(
        ticket_id=task.ticket_id,
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    loop = patches.get("loop") or (lambda **_kw: (result, None))
    with (
        patch("cw.codex_background.run_review_with_fix_loop", side_effect=loop),
        patch("cw.codex_background._record_orchestrator_event"),
        patch("cw.codex_background._post_daemon_verdict_comment"),
        patch(
            "cw.codex_background.resume_pending_confirm",
            return_value=patches.get("resumed"),
        ),
    ):
        _run(sid=sid, task=task, worktree=worktree, client=_client(worktree))
    persisted = load_state().sessions[0].last_result
    assert persisted is not None
    return persisted


def test_review_result_carries_the_stamped_stage_facts(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-3056-stamp")
    (worktree / ".cw").mkdir()
    (worktree / ".cw" / "plan.md").write_text("# plan\n", encoding="utf-8")
    fix = _fix_commit(worktree)
    task = TicketTask(
        ticket_id="T-3056", client="test", stage=Stage.REVIEW, plan_source="generated"
    )

    persisted = _persisted_after_run(worktree, "bg-3056-stamp", task)

    assert persisted["plan_source"] == "generated"
    assert persisted["commits"] == [fix]
    assert persisted["fork_point_sha"] == git_in(worktree, "rev-parse", "origin/main")


def test_review_result_without_a_plan_degrades_to_none_with_a_token(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-3056-noplan")
    task = TicketTask(ticket_id="T-3056", client="test", stage=Stage.REVIEW)

    persisted = _persisted_after_run(worktree, "bg-3056-noplan", task)

    assert persisted["plan_source"] == "none"
    assert persisted["commits"] == []
    friction = persisted["friction_highlights"]
    assert isinstance(friction, list)
    assert any(str(t).startswith("codex_plan_source_none") for t in friction)


def test_resumed_confirm_result_is_stamped_too(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-3056-resumed")
    fix = _fix_commit(worktree)
    task = TicketTask(ticket_id="T-3056", client="test", stage=Stage.REVIEW)
    returned = make_blocked(
        ticket_id="T-3056",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    resumed = CleanConfirmOutcome(
        result=returned, verdict=None, reviewer_label="Codex", fix_loop_footer=False
    )

    persisted = _persisted_after_run(worktree, "bg-3056-resumed", task, resumed=resumed)

    assert persisted["commits"] == [fix]


def test_gate_tokens_ride_the_final_result_exactly_once(
    tmp_config_dir: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
) -> None:
    worktree, _origin = make_git_repo_with_origin("wt-bg-3056-tokens")
    task = TicketTask(ticket_id="T-3056", client="test", stage=Stage.REVIEW)
    result = make_blocked(
        ticket_id="T-3056",
        worktree=worktree,
        reason=CODEX_REVIEW_UNPARSEABLE,
        stage_reached="stage3_review",
    )
    seen: list[object] = []

    def _loop(**kwargs: Any) -> tuple[AutoDevResult, None]:
        tokens = kwargs["gate_tokens"]
        seen.append(tokens)
        tokens.append(_GATES_NONE_FRICTION)
        return result, None

    persisted = _persisted_after_run(worktree, "bg-3056-tokens", task, loop=_loop)

    assert isinstance(seen[0], list)
    friction = persisted["friction_highlights"]
    assert isinstance(friction, list)
    assert friction.count(_GATES_NONE_FRICTION) == 1


# ---------------------------------------------------------------------------
# #3760: the courier rides the one shared snapshot context
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("isolated_backend_layers", "project_walk_stops_at_state_dir")
def test_the_review_stage_builds_one_refreshing_context_with_a_courier(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo_with_origin: Callable[..., tuple[Path, Path]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One context carries ``refresh=True`` and a courier over the stage's runner.

    The same object reaches the codex loop and the pre-loop confirm resume, so
    a claude confirm round run from the codex stage refreshes through the
    codex runner once per pass (#3760).
    """
    from cw.codex_runner import CodexRunResult
    from cw.tracker_io._prompt import REFRESH_TURN_MARKER
    from tests._backend_mcp_helpers import stage_mcp_config
    from tests._shared.bindings_builders import bindings_linear_mcp
    from tests._shared.ticket_context import seeded_row
    from tests._tool_fakes import (
        ScriptedCodexRunner,
        stdin_contains,
        tracker_io_refresh_result,
    )

    stage_mcp_config(monkeypatch, tmp_path, "codex", "enabled")
    worktree, _origin = make_git_repo_with_origin("wt-bg-3760-courier")
    sid = "bg-3760"
    _seed_session(sid)
    returned = _clean_result(
        worktree, "T-3760", sha=git_in(worktree, "rev-parse", "HEAD")
    )
    client = ClientConfig(
        name="test",
        workspace_path=worktree,
        default_branch="main",
        bindings=bindings_linear_mcp(operator_ids=["op-1"]),
    )
    runner = ScriptedCodexRunner().add(
        stdin_contains(REFRESH_TURN_MARKER),
        CodexRunResult(
            0,
            "",
            "",
            output_file_content=tracker_io_refresh_result(title="COURIER-TITLE-3760"),
        ),
    )
    task = TicketTask(ticket_id="T-3760", client="test", stage=Stage.REVIEW)

    with (
        patch(
            "cw.codex_background.context_for_client",
            wraps=codex_background.context_for_client,
        ) as ctx_spy,
        patch(
            "cw.codex_background.load_effective_config",
            return_value=OrchestratorConfig(default_codex_fix_loop_enabled=True),
        ),
        patch(
            "cw.codex_background.resume_pending_confirm", return_value=None
        ) as resume_mock,
        patch(
            "cw.codex_background.run_review_with_fix_loop", return_value=returned
        ) as loop_mock,
        patch("cw.codex_background._post_daemon_verdict_comment"),
    ):
        _run_codex_review_and_complete(
            runner=runner,
            task=task,
            worktree=worktree,
            client=client,
            wall_clock_budget_seconds=None,
            sid=sid,
            sess_name="test/auto-dev/T-3760",
            config_model=None,
            config_reasoning_effort=None,
        )

    (call,) = ctx_spy.call_args_list
    assert call.kwargs["refresh"] is True
    courier = call.kwargs["courier"]
    assert courier is not None
    shared = loop_mock.call_args.kwargs["snapshots"]
    assert resume_mock.call_args.kwargs["snapshots"] is shared
    # The captured courier runs a refresh turn through the stage's runner.
    snapshot = courier(seeded_row(), client)
    assert snapshot.title == "COURIER-TITLE-3760"
    assert len(runner.review_calls) == 1
