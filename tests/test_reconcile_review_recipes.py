"""Tests for cw.reconcile.review_recipes (RFC 0010 P1+P2, GitHub #1096/#1097).

P1 is detect-only: the module classifies dev-queue rows whose PR came back
``changes_requested`` into ``ReviewRecipeCandidate``s. These tests exercise the
detect predicate, the ``_is_candidate`` gating borrowed from ``cw.pr_hydrate``,
and the dual master-switch gate.

P2 (#1097) adds the act phase: ``_act_address_review`` re-validates each
candidate under ``dev_queue_lock()``, emits ``PR_ACTION_TAKEN`` (durably,
before dispatch), and then — outside the lock — dispatches an
``/address-review`` session via ``spawn_create_impl``. A dispatch failure or a
precondition anomaly emits ``PR_ACTION_FAILED`` instead. The act-phase tests
below read the durable event store via ``read_events`` (NOT the ``capture_events``
monkeypatch — ``record_event`` is called from ``cw.reconcile.review_recipes``)
and stub the daemon spawn via the file-local ``stub_spawn`` fixture.
"""

from __future__ import annotations

import fcntl
import json
import subprocess
import typing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args

import pytest
from freezegun import freeze_time
from pydantic import ValidationError

from cw.config import dev_queue_lock as _dev_queue_lock_path
from cw.config import (
    dispatch_loop_lock_file,
    load_effective_clients,
    sessions_lock,
    sessions_lock_file,
)
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.dev_queue.dispositions import (
    _PRE_DISPATCH_STALE_PR_REASON,
    STALE_DISPATCH_GATE_DISPOSITION,
)
from cw.events import read_events, record_event
from cw.exceptions import (
    BaseMergeConflictError,
    CwError,
    CwLockReentrancyError,
    GitTimeoutError,
    HookContextConflictError,
    RemoteRefUnresolvedError,
    WorkerLaunchedError,
    WorktreeError,
    WorktreeOccupiedError,
)
from cw.models import (
    ClientConfig,
    DevQueueStore,
    LaneConfig,
    OrchestratorConfig,
    OrchestratorEventType,
    QueueItemStatus,
    SessionPurpose,
    SessionStatus,
    Stage,
    TicketTask,
)
from cw.models.client import MechanicalConflictRepairConfig
from cw.pr_hydrate import PrAttentionState
from cw.reconcile.deferred import DeferredReconcileJobs, run_post_lock_jobs
from cw.reconcile.review_recipes import (
    _REPEAT_FIRE_ATTENTION_REASON as _REPEAT_FIRE_REASON,
)
from cw.reconcile.review_recipes import (
    RECIPE_ADDRESS_REVIEW,
    RECIPE_ATTENTION_STATES,
    RECIPE_AUTO_FIX_CI,
    RECIPE_ESCALATE_MERGE_BLOCK,
    RECIPE_FIRED_AT_GETTERS,
    RECIPE_REPAIR_CHANGELOG_CONFLICT,
    RECIPE_REPAIR_MECHANICAL_CONFLICT,
    RECIPE_REQUEST_REVIEWER,
    DeferredReviewDispatch,
    ReviewRecipeCandidate,
    _act_address_review,
    _act_auto_fix_ci,
    _act_escalate_merge_block,
    _act_request_reviewer,
    _detect_address_review,
    _detect_auto_fix_ci,
    _detect_escalate_merge_block,
    _detect_repair_changelog_conflict,
    _detect_repair_mechanical_conflict,
    _detect_repeat_fire_counts,
    _detect_request_reviewer,
    _record_pr_action_taken,
    _shared,
    dispatch_deferred_review_jobs,
    resolve_outbound_consent_allowed,
    resolve_review_recipe_enabled,
    run_review_recipes,
)
from cw.reconcile.review_recipes import (
    _detect_repeat_fire_counts as _real_detect_repeat_fire_counts,
)
from cw.reconcile.review_recipes._shared import RepoSlugs, RepoSlugUnavailableError
from cw.reconcile.review_recipes.address_review import _DispatchJob
from cw.reconcile.review_recipes.auto_fix_ci import _RedispatchJob
from cw.reconcile.review_recipes.core import capture_review_repo_slugs
from cw.reconcile.review_recipes.request_reviewer import (
    _dispatch_request_reviewer,
    _ReviewerJob,
)
from cw.review_strategy import ReviewStrategy
from cw.worktree import (
    FetchOutcome,
    FetchResult,
    TickFetchGate,
    create_worktree,
    worktree_path_for,
)
from tests import _git_sandbox
from tests._changelog_repair_helpers import config as _config
from tests._changelog_repair_helpers import enabling_clients_for
from tests._clients_yaml import ClientSpec, write_clients_yaml
from tests._reconcile_helpers import (
    ADDRESS_REVIEW_PROMPT_42,
    HOST_KILL_SENTENCE,
    act_then_dispatch,
    capture_repo_slugs,
    interrupting_spawn,
)
from tests._shared.bindings_builders import bindings_github_cli, bindings_linear_mcp
from tests._shared.claude_home_files import clear_host_mcp_overrides
from tests._shared.git_repos import (
    git_in,
    init_bare_origin,
    occupy_worktree,
    push_commit_to_origin,
    tree_fingerprint,
)

# Reuse the sibling test helpers rather than re-deriving TicketTask / PrState
# construction: _make_task accepts **kwargs (pr_url / pr_state / session_id /
# client / lane), _pr_state builds a PrState with sensible OPEN defaults.
# _client_with_lanes builds a ClientConfig with the given lanes (reused by the
# resolve-precedence tests below).
from tests._worktree_helpers import FakeClock, hanging_run, patch_worktree
from tests.test_pr_hydrate import _pr_state, _watched
from tests.test_reconcile_gate_recipes import _client_with_lanes, _make_task

if typing.TYPE_CHECKING:
    from collections.abc import Callable

_SKILL_PATH = (
    Path(__file__).resolve().parent.parent
    / ".claude"
    / "skills"
    / "address-review"
    / "SKILL.md"
)


def _cr_task(**kwargs: Any) -> Any:
    """A changes_requested candidate task: pr_url + non-terminal PR state."""
    kwargs.setdefault("pr_url", "https://github.com/acme/widgets/pull/42")
    kwargs.setdefault(
        "pr_state", _pr_state(state="OPEN", attention_state="changes_requested")
    )
    return _make_task(**kwargs)


def _enabling_clients() -> dict[str, ClientConfig]:
    """Clients dict opting the default lane into the address-review recipe.

    The direct ``_detect_address_review`` call sites need per-lane enablement
    (RFC 0010 P3): with the default-off floor, a candidate only surfaces when a
    lane (or ticket) opts the recipe in. ``_make_task`` defaults to client
    ``acme`` on lane ``default``, so this dict resolves those tasks enabled.
    """
    return {
        "acme": _client_with_lanes(
            LaneConfig(name="default", review_recipes={RECIPE_ADDRESS_REVIEW: True})
        )
    }


# Dispatch halves for the shared ``act_then_dispatch`` helper
# (tests/_reconcile_helpers.py). Since #1229/#1232 the review-recipe act phases
# only prepare jobs; ``reconcile()`` runs them after ``sessions_lock``
# releases. The tests that exercise act + dispatch end to end (emit-before-
# dispatch, latch, failure trail) pair each real act phase with the SAME
# dispatch code ``reconcile()`` reaches. The real act-phase return shapes are
# pinned directly by tests that call the act phases themselves.


def _dispatch_address_review_jobs(jobs: list[_DispatchJob]) -> list[str]:
    return dispatch_deferred_review_jobs(DeferredReviewDispatch(address_review=jobs))


def _dispatch_auto_fix_ci_jobs(jobs: list[_RedispatchJob]) -> list[str]:
    return dispatch_deferred_review_jobs(DeferredReviewDispatch(auto_fix_ci=jobs))


def _dispatch_reviewer_jobs(jobs: list[_ReviewerJob]) -> list[str]:
    acted = [_dispatch_request_reviewer(job) for job in jobs]
    return [ticket_id for ticket_id in acted if ticket_id is not None]


def _run_review_recipes_and_dispatch(*, config: OrchestratorConfig) -> list[str]:
    """``run_review_recipes`` with a sink, then drain it; the full acted ids.

    Mirrors what a dispatch-loop ``reconcile()`` does: hand the real
    ``run_review_recipes`` a sink, then drain it -- the post-lock jobs (the
    reviewer request, #1232) first, then the review dispatch. The reviewer
    request's acted id is not reported (its job's return value is discarded,
    as in ``reconcile()``), so the result is address_review, auto_fix_ci, then
    escalate_merge_block.
    """
    jobs = DeferredReconcileJobs(review=DeferredReviewDispatch())
    repo_slugs = capture_review_repo_slugs(config=config, dispatching=True)
    acted = run_review_recipes(config=config, jobs=jobs, repo_slugs=repo_slugs)
    run_post_lock_jobs(jobs)
    assert jobs.review is not None
    return dispatch_deferred_review_jobs(jobs.review) + acted


@pytest.mark.parametrize(
    "attention_state",
    ["ci_failing", "merge_blocked", "no_reviewer", "ready_to_approve", None],
)
def test_detect_address_review_only_changes_requested_negative(
    attention_state: str | None,
) -> None:
    task = _make_task(
        pr_url="https://github.com/acme/widgets/pull/42",
        pr_state=_pr_state(state="OPEN", attention_state=attention_state),
    )
    assert (
        _detect_address_review([task], clients=_enabling_clients(), config=_config())
        == []
    )


def test_detect_address_review_only_changes_requested_positive() -> None:
    task = _cr_task()
    candidates = _detect_address_review(
        [task], clients=_enabling_clients(), config=_config()
    )
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.recipe == RECIPE_ADDRESS_REVIEW
    assert candidate.attention_state == "changes_requested"
    assert candidate.pr_url == "https://github.com/acme/widgets/pull/42"
    assert candidate.ticket_id == task.ticket_id
    assert candidate.client == task.client
    assert candidate.lane == task.lane


def test_detect_address_review_requires_is_candidate() -> None:
    # No pr_url -> _is_candidate False -> not a candidate even if the state
    # would otherwise qualify.
    no_url = _make_task(
        pr_url=None,
        pr_state=_pr_state(state="OPEN", attention_state="changes_requested"),
    )
    assert (
        _detect_address_review([no_url], clients=_enabling_clients(), config=_config())
        == []
    )
    # Terminal PR state -> _is_candidate False regardless of attention_state.
    merged = _make_task(
        pr_url="https://github.com/acme/widgets/pull/42",
        pr_state=_pr_state(state="MERGED", attention_state="changes_requested"),
    )
    assert (
        _detect_address_review([merged], clients=_enabling_clients(), config=_config())
        == []
    )


def test_detect_address_review_pr_state_none_guard() -> None:
    # pr_url set but pr_state None: _is_candidate is True (hydratable), but the
    # detect phase requires an actual pr_state to read attention_state from.
    task = _make_task(pr_url="https://github.com/acme/widgets/pull/42", pr_state=None)
    assert (
        _detect_address_review([task], clients=_enabling_clients(), config=_config())
        == []
    )


def test_run_review_recipes_master_switch_off_is_noop() -> None:
    config = OrchestratorConfig()  # review_recipes_enabled defaults False
    assert config.review_recipes_enabled is False
    assert _run_review_recipes_and_dispatch(config=config) == []
    # Dual gating: _detect_address_review gates on the switch itself too, so a
    # direct call with the switch off returns [] even given a live candidate.
    assert (
        _detect_address_review([_cr_task()], clients=_enabling_clients(), config=config)
        == []
    )


# --- #2740 containment: a stale_dispatch_gate park that recorded its open PR.

# (recipe, detector, the attention_state it fires on) for all five recipes.
_GATE_ROW_RECIPES: list[tuple[str, Callable[..., list[ReviewRecipeCandidate]], str]] = [
    (RECIPE_ADDRESS_REVIEW, _detect_address_review, "changes_requested"),
    (RECIPE_AUTO_FIX_CI, _detect_auto_fix_ci, "ci_failing"),
    (RECIPE_REQUEST_REVIEWER, _detect_request_reviewer, "no_reviewer"),
    (RECIPE_ESCALATE_MERGE_BLOCK, _detect_escalate_merge_block, "merge_blocked"),
    (
        RECIPE_REPAIR_CHANGELOG_CONFLICT,
        _detect_repair_changelog_conflict,
        "merge_blocked",
    ),
]
_GATE_ROW_RECIPE_IDS = [recipe for recipe, _, _ in _GATE_ROW_RECIPES]


def _gate_parked_row(attention_state: str) -> TicketTask:
    """A BLOCKED_ON_USER PLAN-stage gate park carrying its recorded open PR."""
    return _make_task(
        stage=Stage.PLAN,
        session_id=None,
        disposition=STALE_DISPATCH_GATE_DISPOSITION,
        blocked_reason=_PRE_DISPATCH_STALE_PR_REASON,
        pr_url="https://github.com/acme/widgets/pull/42",
        pr_state=_pr_state(
            attention_state=attention_state,
            mergeable="CONFLICTING",
            merge_state_status="DIRTY",
        ),
    )


@pytest.mark.parametrize(
    ("recipe", "detector", "attention_state"),
    _GATE_ROW_RECIPES,
    ids=_GATE_ROW_RECIPE_IDS,
)
def test_gate_parked_row_with_pr_url_yields_no_candidate_by_default(
    recipe: str,
    detector: Callable[..., list[ReviewRecipeCandidate]],
    attention_state: str,
) -> None:
    """Default config never acts on a gate park's recorded PR (#2740)."""
    task = _gate_parked_row(attention_state)

    assert detector([task], clients={}, config=OrchestratorConfig()) == []
    # Master switch on, but the per-lane default-off floor still holds.
    assert detector([task], clients={}, config=_config()) == []


@pytest.mark.parametrize(
    ("recipe", "detector", "attention_state"),
    _GATE_ROW_RECIPES,
    ids=_GATE_ROW_RECIPE_IDS,
)
def test_gate_parked_row_opt_in_semantics_are_status_agnostic(
    recipe: str,
    detector: Callable[..., list[ReviewRecipeCandidate]],
    attention_state: str,
) -> None:
    """Explicitly opted in, the four status-agnostic recipes see the row; the
    COMPLETED-only changelog repair does not (#2740 pins opt-in semantics)."""
    task = _gate_parked_row(attention_state)

    candidates = detector(
        [task], clients=enabling_clients_for(recipe), config=_config()
    )

    if recipe == RECIPE_REPAIR_CHANGELOG_CONFLICT:
        assert candidates == []
    else:
        assert [(c.recipe, c.ticket_id, c.pr_url) for c in candidates] == [
            (recipe, task.ticket_id, task.pr_url)
        ]


def test_run_review_recipes_loads_from_dev_queue(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    # Exercises the actual wiring core.py calls: run_review_recipes's own
    # detect → act path, not just the pure _detect_address_review helper.
    # Ticket-level override opts the recipe in (highest tier) so the candidate
    # surfaces; a resolvable client + a real worktree let the act phase dispatch.
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("run-review-recipes")
    task = _cr_task(
        review_recipes={RECIPE_ADDRESS_REVIEW: True}, worktree_path=worktree
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = _run_review_recipes_and_dispatch(config=_config())

    # P2 now acts: run_review_recipes returns the acted ticket_ids.
    assert acted == [task.ticket_id]
    assert stub_spawn.calls[0]["prompt"] == ADDRESS_REVIEW_PROMPT_42
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert any(e.correlation_id == task.ticket_id for e in taken)
    # GitHub #1206 / #2507: the row's address_review_fired_at latch is
    # committed after dispatch, so the on-disk snapshot is unchanged EXCEPT for
    # that field.
    after_task = load_dev_queue().tasks[0]
    assert after_task.address_review_fired_at is not None
    assert after_task.model_copy(update={"address_review_fired_at": None}) == task


def test_run_review_recipes_master_switch_off_defers_nothing() -> None:
    """The real entry point with the switch off acts on nothing and leaves the
    caller's sink empty (#1229, #1232)."""
    jobs = DeferredReconcileJobs(review=DeferredReviewDispatch())

    assert run_review_recipes(config=OrchestratorConfig(), jobs=jobs) == []
    assert jobs == DeferredReconcileJobs(review=DeferredReviewDispatch())


def test_act_phases_return_jobs_and_dispatch_nothing(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1229: the two act phases prepare (PR_ACTION_TAKEN, latch left armed)
    and hand the dispatch back as jobs in the caller's sink -- no spawn, no
    requeue, until the caller runs them via dispatch_deferred_review_jobs, which
    commits each latch after its outcome (#2507). The auto_fix_ci job runs no
    dispatch tick of its own."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    ticks: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "cw.dispatch.run_dispatch_loop", lambda **kwargs: ticks.append(kwargs)
    )
    ar_task = _cr_task(
        ticket_id="GEN-1",
        review_recipes={RECIPE_ADDRESS_REVIEW: True},
        worktree_path=make_git_repo("deferred-ar"),
    )
    ci_task = _cr_task(
        ticket_id="GEN-2",
        review_recipes={RECIPE_AUTO_FIX_CI: True},
        pr_state=_pr_state(
            state="OPEN", attention_state="ci_failing", failing_checks=["lint"]
        ),
    )
    save_dev_queue(DevQueueStore(tasks=[ar_task, ci_task]))

    deferred = DeferredReviewDispatch()
    acted = run_review_recipes(
        config=_config(),
        jobs=DeferredReconcileJobs(review=deferred),
        repo_slugs=capture_review_repo_slugs(config=_config(), dispatching=True),
    )

    assert acted == []
    assert [j.ticket_id for j in deferred.address_review] == ["GEN-1"]
    assert [j.ticket_id for j in deferred.auto_fix_ci] == ["GEN-2"]
    assert stub_spawn.calls == []
    assert ticks == []
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert {e.correlation_id for e in taken} == {"GEN-1", "GEN-2"}
    tasks = {t.ticket_id: t for t in load_dev_queue().tasks}
    assert tasks["GEN-1"].address_review_fired_at is None
    assert tasks["GEN-2"].auto_fix_ci_fired_at is None

    # Executing the jobs is what spawns, in address_review -> auto_fix_ci order.
    assert dispatch_deferred_review_jobs(deferred) == ["GEN-1", "GEN-2"]
    assert [c["prompt"] for c in stub_spawn.calls] == [ADDRESS_REVIEW_PROMPT_42]
    assert ticks == []
    tasks = {t.ticket_id: t for t in load_dev_queue().tasks}
    assert tasks["GEN-1"].address_review_fired_at is not None
    assert tasks["GEN-2"].auto_fix_ci_fired_at is not None


def test_run_review_recipes_without_a_sink_skips_the_dispatching_recipes(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#1229: a sink with no review member (a reconcile() call that will not
    dispatch review jobs) runs neither address_review nor auto_fix_ci -- no
    latch stamped, no PR_ACTION_TAKEN -- while request_reviewer and
    escalate_merge_block still run."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    ar_task = _cr_task(
        ticket_id="GEN-1",
        review_recipes={RECIPE_ADDRESS_REVIEW: True},
        worktree_path=make_git_repo("nosink-ar"),
    )
    ci_task = _cr_task(
        ticket_id="GEN-2",
        review_recipes={RECIPE_AUTO_FIX_CI: True},
        pr_state=_pr_state(
            state="OPEN", attention_state="ci_failing", failing_checks=["lint"]
        ),
    )
    mb_task = _cr_task(
        ticket_id="GEN-3",
        review_recipes={RECIPE_ESCALATE_MERGE_BLOCK: True},
        pr_state=_pr_state(state="OPEN", attention_state="merge_blocked"),
    )
    save_dev_queue(DevQueueStore(tasks=[ar_task, ci_task, mb_task]))

    acted = run_review_recipes(config=_config(), jobs=DeferredReconcileJobs())

    assert acted == ["GEN-3"]
    assert stub_spawn.calls == []
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert [e.correlation_id for e in taken] == ["GEN-3"]
    tasks = {t.ticket_id: t for t in load_dev_queue().tasks}
    assert tasks["GEN-1"].address_review_fired_at is None
    assert tasks["GEN-2"].auto_fix_ci_fired_at is None
    assert tasks["GEN-3"].escalate_merge_block_fired_at is not None


def test_run_review_recipes_appends_each_recipes_jobs_before_the_next_runs(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1229: a recipe's jobs reach the sink the moment its act returns, so an
    exception in a LATER recipe leaves the earlier job in the caller's hands,
    and the exception still propagates. The latch is deliberately unstamped
    (#2507): it commits only after the dispatch, so a skipped drain
    self-heals on the next tick."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    ar_task = _cr_task(
        ticket_id="GEN-1",
        review_recipes={RECIPE_ADDRESS_REVIEW: True},
        worktree_path=make_git_repo("sink-early"),
    )
    save_dev_queue(DevQueueStore(tasks=[ar_task]))

    def _boom(*_args: object, **_kwargs: object) -> list[str]:
        msg = "later recipe exploded"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.reconcile.review_recipes.core._act_auto_fix_ci", _boom)
    sink = DeferredReviewDispatch()

    repo_slugs = capture_review_repo_slugs(config=_config(), dispatching=True)

    with pytest.raises(RuntimeError, match="later recipe exploded"):
        run_review_recipes(
            config=_config(),
            jobs=DeferredReconcileJobs(review=sink),
            repo_slugs=repo_slugs,
        )

    assert [j.ticket_id for j in sink.address_review] == ["GEN-1"]
    assert load_dev_queue().tasks[0].address_review_fired_at is None


def test_dispatch_deferred_review_jobs_isolates_a_failing_job(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A job whose dispatch raises is logged + PR_ACTION_FAILED'd and skipped;
    its sibling still dispatches and only the success is reported acted."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    tasks = [
        _cr_task(
            ticket_id=ticket_id,
            pr_url=f"https://github.com/acme/widgets/pull/{number}",
            review_recipes={RECIPE_ADDRESS_REVIEW: True},
            worktree_path=make_git_repo(f"iso-{ticket_id}"),
        )
        for ticket_id, number in (("GEN-1", 41), ("GEN-2", 42))
    ]
    save_dev_queue(DevQueueStore(tasks=tasks))
    candidates = [_candidate_for(t) for t in tasks]
    clients = load_effective_clients()
    jobs = _act_address_review(
        candidates,
        clients=clients,
        repo_slugs=capture_repo_slugs(candidates, clients=clients),
    )

    def _fail_first(**kwargs: Any) -> None:
        if kwargs["prompt"].splitlines()[0].endswith(" 41"):
            msg = "spawn refused"
            raise CwError(msg)

    stub_spawn.side_effect = _fail_first

    with caplog.at_level("WARNING", logger="cw.reconcile.review_recipes"):
        acted = dispatch_deferred_review_jobs(
            DeferredReviewDispatch(address_review=jobs)
        )

    assert acted == ["GEN-2"]
    assert len(stub_spawn.calls) == 2
    assert "review_recipe_dispatch_failed ticket=GEN-1" in caplog.text
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert [e.correlation_id for e in failed] == ["GEN-1"]


def test_draft_pr_never_a_candidate() -> None:
    # Draft PRs derive attention_state None (Row 0), which never qualifies.
    task = _make_task(
        pr_url="https://github.com/acme/widgets/pull/42",
        pr_state=_pr_state(state="OPEN", attention_state=None),
    )
    assert (
        _detect_address_review([task], clients=_enabling_clients(), config=_config())
        == []
    )


def test_closed_pr_never_a_candidate() -> None:
    # Ported wiki lesson "Abandoned PR auto-completion" (session:94a665a5): a PR
    # closed on GitHub without merge is terminal, so _is_candidate is False and
    # no review recipe ever fires on it — even with a stale changes_requested
    # attention_state left on the row. cw's analogue of review_monitor auto-
    # completing an abandoned PR out of the monitored queue.
    task = _make_task(
        pr_url="https://github.com/acme/widgets/pull/42",
        pr_state=_pr_state(state="CLOSED", attention_state="changes_requested"),
    )
    assert (
        _detect_address_review([task], clients=_enabling_clients(), config=_config())
        == []
    )


def test_detect_address_review_surfaces_sessionless_candidate() -> None:
    task = _cr_task(session_id=None)
    candidates = _detect_address_review(
        [task], clients=_enabling_clients(), config=_config()
    )
    assert len(candidates) == 1
    assert candidates[0].session_id is None


def test_address_review_skill_file_exists() -> None:
    assert _SKILL_PATH.is_file()
    assert _SKILL_PATH.read_text(encoding="utf-8").strip() != ""


class TestResolveReviewRecipeEnabled:
    """3-tier precedence for resolve_review_recipe_enabled (RFC 0010 P3)."""

    def test_resolve_review_recipe_enabled_ticket_overrides_lane(self) -> None:
        """A ticket-level override beats an enabling lane map (True) and a
        disabling lane map (False), in both directions."""
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(name="default", review_recipes={RECIPE_ADDRESS_REVIEW: True})
            )
        }
        task_off = _make_task(review_recipes={RECIPE_ADDRESS_REVIEW: False})
        assert (
            resolve_review_recipe_enabled(task_off, clients, RECIPE_ADDRESS_REVIEW)
            is False
        )
        clients_off = {
            "acme": _client_with_lanes(
                LaneConfig(
                    name="default", review_recipes={RECIPE_ADDRESS_REVIEW: False}
                )
            )
        }
        task_on = _make_task(review_recipes={RECIPE_ADDRESS_REVIEW: True})
        assert (
            resolve_review_recipe_enabled(task_on, clients_off, RECIPE_ADDRESS_REVIEW)
            is True
        )

    def test_resolve_review_recipe_enabled_lane_overrides_default(self) -> None:
        """With no ticket override, the lane map wins over the default floor."""
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(name="default", review_recipes={RECIPE_ADDRESS_REVIEW: True})
            )
        }
        task = _make_task()  # no ticket-level override
        assert (
            resolve_review_recipe_enabled(task, clients, RECIPE_ADDRESS_REVIEW) is True
        )

    def test_resolve_review_recipe_enabled_default_off(self) -> None:
        """No override anywhere falls through to the hardcoded default-off floor."""
        task = _make_task()
        # No client at all.
        assert resolve_review_recipe_enabled(task, {}, RECIPE_ADDRESS_REVIEW) is False
        # Lane present but carries no review_recipes map -> default floor.
        clients = {"acme": _client_with_lanes(LaneConfig(name="default"))}
        assert (
            resolve_review_recipe_enabled(task, clients, RECIPE_ADDRESS_REVIEW) is False
        )

    def test_mechanical_floor_follows_client_entry(self) -> None:
        """#2917: with no ticket or lane value, the floor is "the entry exists"."""
        task = _make_task()
        bare = {"acme": _client_with_lanes(LaneConfig(name="default"))}
        entry = {"acme": _mechanical_client(LaneConfig(name="default"))}

        assert (
            resolve_review_recipe_enabled(task, bare, RECIPE_REPAIR_MECHANICAL_CONFLICT)
            is False
        )
        assert (
            resolve_review_recipe_enabled(
                task, entry, RECIPE_REPAIR_MECHANICAL_CONFLICT
            )
            is True
        )
        assert (
            resolve_review_recipe_enabled(task, {}, RECIPE_REPAIR_MECHANICAL_CONFLICT)
            is False
        )

    def test_mechanical_lane_false_overrides_entry(self) -> None:
        lane = LaneConfig(
            name="default", review_recipes={RECIPE_REPAIR_MECHANICAL_CONFLICT: False}
        )
        clients = {"acme": _mechanical_client(lane)}

        assert (
            resolve_review_recipe_enabled(
                _make_task(), clients, RECIPE_REPAIR_MECHANICAL_CONFLICT
            )
            is False
        )

    def test_mechanical_lane_true_without_entry_still_no_candidate(self) -> None:
        """A lane ``true`` forces the resolver on, but detect still needs the
        entry: it carries the globs and the commands."""
        lane = LaneConfig(
            name="default", review_recipes={RECIPE_REPAIR_MECHANICAL_CONFLICT: True}
        )
        clients = {"acme": _client_with_lanes(lane)}
        task = _make_task(
            status=QueueItemStatus.COMPLETED,
            pr_url=_PR_URL,
            pr_state=_pr_state(
                attention_state="merge_blocked",
                mergeable="CONFLICTING",
                merge_state_status="DIRTY",
            ),
        )

        assert resolve_review_recipe_enabled(
            task, clients, RECIPE_REPAIR_MECHANICAL_CONFLICT
        )
        assert (
            _detect_repair_mechanical_conflict(
                [task], clients=clients, config=_config()
            )
            == []
        )

    def test_resolve_review_recipe_enabled_missing_client_or_lane_no_raise(
        self,
    ) -> None:
        """Missing client, missing lane, and an unrecognized recipe_name all
        fall through to the default with no exception."""
        # Client absent from the map.
        ghost = _make_task(client="ghost")
        assert resolve_review_recipe_enabled(ghost, {}, RECIPE_ADDRESS_REVIEW) is False
        # Client present but the task's lane is not among its lanes.
        clients = {
            "acme": _client_with_lanes(
                LaneConfig(name="other", review_recipes={RECIPE_ADDRESS_REVIEW: True})
            )
        }
        assert (
            resolve_review_recipe_enabled(_make_task(), clients, RECIPE_ADDRESS_REVIEW)
            is False
        )
        # Unrecognized recipe_name -> .get fallback False, not KeyError.
        assert (
            resolve_review_recipe_enabled(_make_task(), {}, "nonexistent_recipe")
            is False
        )

    def test_unrecognized_review_recipe_key_rejected(self) -> None:
        """All four recipe names are accepted; an unrecognized key fails loud
        on both TicketTask and LaneConfig (RFC 0010 P4 extends the set)."""
        all_four = {
            RECIPE_ADDRESS_REVIEW: True,
            RECIPE_AUTO_FIX_CI: True,
            RECIPE_REQUEST_REVIEWER: False,
            RECIPE_ESCALATE_MERGE_BLOCK: True,
        }
        assert (
            TicketTask(
                ticket_id="X", client="acme", review_recipes=all_four
            ).review_recipes
            == all_four
        )
        assert (
            LaneConfig(name="default", review_recipes=all_four).review_recipes
            == all_four
        )
        with pytest.raises(ValidationError):
            TicketTask(ticket_id="X", client="acme", review_recipes={"bogus": True})
        with pytest.raises(ValidationError):
            LaneConfig(name="default", review_recipes={"bogus": True})


def test_config_reference_documents_review_recipes() -> None:
    """CONFIG_REFERENCE.md documents every review recipe + the strategy section."""
    doc = (
        Path(__file__).resolve().parent.parent / "config" / "CONFIG_REFERENCE.md"
    ).read_text(encoding="utf-8")
    assert "review_recipes" in doc
    assert "Review Recipe Enablement" in doc
    for recipe in (
        RECIPE_ADDRESS_REVIEW,
        RECIPE_AUTO_FIX_CI,
        RECIPE_REQUEST_REVIEWER,
        RECIPE_ESCALATE_MERGE_BLOCK,
    ):
        assert recipe in doc
    assert "Review Strategy" in doc


# --- RFC 0010 P2 act-phase (#1097) -----------------------------------------


class _SpawnRecorder:
    """Records spawn_create_impl calls and applies an optional side effect.

    File-local (only the P2 act-phase tests need it) — honours PYTHON-PATTERNS
    "never add features to a global fixture if only a subset needs them". The
    patch target is ``cw.spawn.spawn_create_impl`` because ``_act_address_review``
    imports it function-locally, resolving the name from ``cw.spawn`` at call
    time.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.side_effect: Any = None

    def __call__(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        if self.side_effect is not None:
            self.side_effect(**kwargs)
        return "spawned-session-id"


@pytest.fixture
def stub_spawn(monkeypatch: pytest.MonkeyPatch) -> _SpawnRecorder:
    """Stub ``cw.spawn.spawn_create_impl`` with a recording fake."""
    recorder = _SpawnRecorder()
    monkeypatch.setattr("cw.spawn.spawn_create_impl", recorder)
    return recorder


def _candidate_for(task: TicketTask) -> ReviewRecipeCandidate:
    """Build the detect-phase candidate matching *task* (act tests skip detect)."""
    assert task.pr_url is not None
    assert task.pr_state is not None
    return ReviewRecipeCandidate(
        ticket_id=task.ticket_id,
        client=task.client,
        lane=task.lane,
        recipe=RECIPE_ADDRESS_REVIEW,
        attention_state="changes_requested",
        pr_url=task.pr_url,
        evidence={"review_decision": task.pr_state.review_decision},
        session_id=task.session_id,
    )


def test_address_review_prompt_carries_the_host_kill_rule(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#4062: the worker is headless=False, so the prompt is its only guard.

    The command stays the first line, so the PR number is still its argument.
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _cr_task(
        review_recipes={RECIPE_ADDRESS_REVIEW: True},
        worktree_path=make_git_repo("address-review-host-kill"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    _run_review_recipes_and_dispatch(config=_config())

    prompt = stub_spawn.calls[0]["prompt"]
    assert prompt.splitlines()[:2] == ["/address-review 42", ""]
    assert HOST_KILL_SENTENCE in prompt


def test_pr_action_taken_emitted_before_mutation(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """PR_ACTION_TAKEN is durably recorded BEFORE spawn_create_impl runs.

    The stub, when invoked, reads the durable store and asserts the
    PR_ACTION_TAKEN for this ticket already exists — proving strict
    emit-before-dispatch ordering (the event fires inside the lock; the spawn
    strictly afterward, outside it).
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("action-taken")
    task = _cr_task(
        worktree_path=worktree,
        pr_state=_pr_state(
            state="OPEN",
            attention_state="changes_requested",
            review_decision="CHANGES_REQUESTED",
        ),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    def _assert_taken_recorded(**_kwargs: Any) -> None:
        taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        assert any(e.correlation_id == task.ticket_id for e in taken)

    stub_spawn.side_effect = _assert_taken_recorded

    acted = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert len(stub_spawn.calls) == 1
    call = stub_spawn.calls[0]
    assert call["prompt"] == ADDRESS_REVIEW_PROMPT_42
    # Why: /address-review emits no AUTO_DEV_RESULT sentinel, and since ADR-0014 a
    # headless session without one defers forever in the Stop hook (never
    # COMPLETED, worktree pinned SKIP_LIVE). Mirrors fix_agent.dispatch_fix_agent
    # (#2031).
    assert call["headless"] is False
    # Pins the unchanged IMPL default: no SessionPurpose override is passed.
    assert "purpose" not in call
    assert call["label"] == "address-review-42"
    assert call["ticket_id"] == task.ticket_id
    assert call["lane"] == task.lane
    # P2 dispatches with NO dev-queue correlation (Resolution 6): no task kwarg.
    assert "task" not in call
    # The PR_ACTION_TAKEN payload carries the 8 keys off the re-loaded row.
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    payload = taken[-1].payload
    assert payload["ticket_id"] == task.ticket_id
    assert payload["client"] == "acme"
    assert payload["recipe"] == RECIPE_ADDRESS_REVIEW
    assert payload["pr_url"] == task.pr_url
    assert payload["attention_state"] == "changes_requested"
    # evidence_snapshot carries the exact field that licensed changes_requested.
    assert payload["evidence_snapshot"] == {"review_decision": "CHANGES_REQUESTED"}
    # No PR_ACTION_FAILED on the happy path.
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    # GitHub #1206 / #2507: the row's address_review_fired_at latch is
    # committed after dispatch, so the on-disk snapshot is unchanged EXCEPT for
    # that field.
    after_task = load_dev_queue().tasks[0]
    assert after_task.address_review_fired_at is not None
    assert after_task.model_copy(update={"address_review_fired_at": None}) == task


@pytest.fixture(autouse=True)
def _no_host_mcp_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the host's managed MCP config and CLAUDE_CONFIG_DIR out (#4106)."""
    clear_host_mcp_overrides(monkeypatch)


@pytest.mark.parametrize(
    ("bindings", "narrowed"),
    [
        (bindings_github_cli(), True),
        (bindings_linear_mcp(harnesses=("claude-native",)), False),
    ],
    ids=["extra-name-unresolved", "tickets-unresolved"],
)
def test_unresolved_profile_name_leaves_address_review_latch_untouched(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    bindings: Any,
    narrowed: bool,
) -> None:
    """An unresolved profile name never fails the address-review action (#4106).

    The real ``spawn_create_impl`` runs (only the daemon is faked): the worker
    spawns, no PR_ACTION_FAILED is emitted, the ticket is reported acted and the
    ``address_review_fired_at`` latch is committed, as for a resolved profile.
    """
    from cw.native_daemon import FakeNativeDaemonClient

    daemon = FakeNativeDaemonClient()
    monkeypatch.setattr("cw.spawn.get_native_daemon_client", lambda: daemon)
    profile = {"extra_mcp_servers": ["not-defined-anywhere"]}
    write_clients_yaml(
        ClientSpec(
            "acme",
            tmp_config_dir,
            default_branch="main",
            extra={
                "worker_profile": profile,
                "bindings": bindings.model_dump(mode="json", exclude_none=True),
            },
        )
    )
    worktree = make_git_repo("profile-unresolved")
    task = _cr_task(
        worktree_path=worktree,
        pr_state=_pr_state(
            state="OPEN",
            attention_state="changes_requested",
            review_decision="CHANGES_REQUESTED",
        ),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert len(daemon.spawn_calls) == 1
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    after_task = load_dev_queue().tasks[0]
    assert after_task.address_review_fired_at is not None
    assert after_task.model_copy(update={"address_review_fired_at": None}) == task
    argv = daemon.spawn_extra_args[0] or []
    assert ("--strict-mcp-config" in argv) is narrowed


def test_lane_in_needs_attention_payload_matches_task_lane(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """Integration (#1333): the ``lane`` threaded through ``_prepare_dispatch_job``
    into ``_record_pr_action_taken`` (representative call site, address_review
    recipe) survives end-to-end through ``_act_address_review``'s repeat-fire
    escalation into the SESSION_NEEDS_ATTENTION payload, and matches the
    triggering task's own ``lane`` — not the default."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("lane-integration")
    task = _cr_task(
        worktree_path=worktree,
        lane="bugs",
        pr_state=_pr_state(
            state="OPEN",
            attention_state="changes_requested",
            review_decision="CHANGES_REQUESTED",
        ),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    cfg = _config(
        review_recipe_repeat_fire_threshold=1,
        review_recipe_repeat_fire_window_minutes=20,
    )

    acted = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
        config=cfg,
        repeat_fire_counts={},
    )

    assert acted == [task.ticket_id]
    attn = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
    assert len(attn) == 1
    assert attn[0].payload["lane"] == task.lane == "bugs"


@pytest.mark.parametrize("stale_state", ["ready_to_approve", None])
def test_stale_attention_state_skips_silently(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    stale_state: str | None,
) -> None:
    """A re-loaded row no longer at changes_requested is a SILENT skip.

    The detect-time candidate said changes_requested, but the re-loaded row's
    pr_state has moved on (or vanished) — no spawn, no PR_ACTION_* event, [].
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("stale")
    if stale_state is None:
        task = _make_task(
            pr_url="https://github.com/acme/widgets/pull/42",
            pr_state=None,
            worktree_path=worktree,
        )
    else:
        task = _make_task(
            pr_url="https://github.com/acme/widgets/pull/42",
            pr_state=_pr_state(state="OPEN", attention_state=stale_state),
            worktree_path=worktree,
        )
    save_dev_queue(DevQueueStore(tasks=[task]))
    # The candidate is stale — it claims changes_requested.
    candidate = ReviewRecipeCandidate(
        ticket_id=task.ticket_id,
        client=task.client,
        lane=task.lane,
        recipe=RECIPE_ADDRESS_REVIEW,
        attention_state="changes_requested",
        pr_url="https://github.com/acme/widgets/pull/42",
        evidence={"review_decision": "CHANGES_REQUESTED"},
        session_id=task.session_id,
    )

    assert (
        act_then_dispatch(
            _act_address_review,
            _dispatch_address_review_jobs,
            [candidate],
            clients=load_effective_clients(),
        )
        == []
    )
    assert stub_spawn.calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def test_no_self_deadlock_under_dev_queue_lock(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """The spawn runs OUTSIDE dev_queue_lock() — no self-deadlock.

    The stub takes a non-blocking probe lock (LOCK_EX | LOCK_NB) on the
    dev-queue lock file at spawn time. fcntl.flock locks are held per open
    file description, not per-process, so a still-held lock from the act
    phase would deny this second acquisition even from the same process. If
    the act phase ever re-entered dev_queue_lock() around the dispatch (a
    self-deadlock regression), the probe raises BlockingIOError instead of
    hanging — this repo has no pytest-timeout/CI job timeout, so a blocking
    re-acquire here would hang the whole CI job rather than fail fast.
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("no-deadlock")
    task = _cr_task(worktree_path=worktree)
    save_dev_queue(DevQueueStore(tasks=[task]))

    def _probe_lock_released(**_kwargs: Any) -> None:
        fd = _dev_queue_lock_path().open("w")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pytest.fail(
                "dev_queue_lock() still held during dispatch — self-deadlock regression"
            )
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            fd.close()

    stub_spawn.side_effect = _probe_lock_released

    assert act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
    ) == [task.ticket_id]


@pytest.mark.lock_violations_expected("reentry")
def test_reconcile_reentry_guard_fires_and_is_swallowed(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dispatching a review-recipe spawn under a held sessions_lock raises, not hangs.

    Pins the #1228 guard's tolerance, which still backstops the #1229
    deferral: dispatching under a held lock (which reconcile() no longer does
    -- see tests/test_reconcile_core.py::TestReviewRecipeDispatchRunsPostLock)
    must stay a caught, logged failure rather than a hang.

    Stands in for the pre-#1229 chain (GitHub #1228): reconcile() holds
    sessions_lock() -> ... -> run_review_recipes -> _act_address_review ->
    _dispatch_address_review -> spawn_create_impl -> a nested sessions_lock()
    acquisition on the same thread. The outer ``with sessions_lock():`` below
    stands in for reconcile()'s own lock hold. Before the #1228 fix this
    scenario hangs forever in flock(); after the fix, CwLockReentrancyError
    propagates out of the nested acquisition, into _dispatch_address_review's
    ``except CwError``, and is converted to a logged PR_ACTION_FAILED
    correction instead of a call-site change.
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _cr_task(
        review_recipes={RECIPE_ADDRESS_REVIEW: True},
        worktree_path=make_git_repo("reentry"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    probed = {"lock_held": False}
    captured: list[BaseException] = []

    def _spawn_reentering_the_lock(**_kwargs: Any) -> None:
        # Non-blocking probe proves the outer sessions_lock() is genuinely
        # held (not just assumed) before exercising the real reentry path.
        fd = sessions_lock_file().open("w")
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            probed["lock_held"] = True
        finally:
            fd.close()
        try:
            with sessions_lock():
                pass
        except CwLockReentrancyError as exc:
            # Record the exact exception raised (not just "some CwError")
            # before letting it propagate into _dispatch_address_review's
            # `except CwError` handler, so the outer assertions below can
            # confirm the guard — not some other failure — fired.
            captured.append(exc)
            raise

    monkeypatch.setattr("cw.spawn.spawn_create_impl", _spawn_reentering_the_lock)
    candidates = [_candidate(task, RECIPE_ADDRESS_REVIEW, "changes_requested")]
    clients = load_effective_clients()
    # Captured before the outer lock, as reconcile() does (#2564): the slug
    # capture runs git, which must not run under sessions_lock.
    repo_slugs = capture_repo_slugs(candidates, clients=clients)

    with sessions_lock():
        acted = act_then_dispatch(
            _act_address_review,
            _dispatch_address_review_jobs,
            candidates,
            clients=clients,
            repo_slugs=repo_slugs,
        )

    assert acted == []
    assert probed["lock_held"] is True
    assert len(captured) == 1
    assert isinstance(captured[0], CwLockReentrancyError)
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id


def test_action_failure_emits_pr_action_failed(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A spawn CwError emits PR_ACTION_FAILED; a sibling candidate still fires.

    PR_ACTION_TAKEN is recorded (emit-before-dispatch), then the spawn raises,
    so PR_ACTION_FAILED is emitted with the error and correlation_id. The loop
    continues: a second candidate whose spawn succeeds still dispatches.
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    wt1 = make_git_repo("fail-1")
    wt2 = make_git_repo("fail-2")
    task1 = _cr_task(
        ticket_id="GEN-1",
        pr_url="https://github.com/acme/widgets/pull/42",
        worktree_path=wt1,
    )
    task2 = _cr_task(
        ticket_id="GEN-2",
        pr_url="https://github.com/acme/widgets/pull/99",
        worktree_path=wt2,
    )
    save_dev_queue(DevQueueStore(tasks=[task1, task2]))

    boom_msg = "boom"

    def _raise_for_gen1(**kwargs: Any) -> None:
        if kwargs["ticket_id"] == "GEN-1":
            raise CwError(boom_msg)

    stub_spawn.side_effect = _raise_for_gen1

    with caplog.at_level("WARNING"):
        acted = act_then_dispatch(
            _act_address_review,
            _dispatch_address_review_jobs,
            [_candidate_for(task1), _candidate_for(task2)],
            clients=load_effective_clients(),
        )

    # GEN-2 still dispatched despite GEN-1 failing.
    assert acted == ["GEN-2"]
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert {e.correlation_id for e in taken} == {"GEN-1", "GEN-2"}
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == "GEN-1"
    assert failed[0].payload["ticket_id"] == "GEN-1"
    assert boom_msg in failed[0].payload["error"]
    assert any("dispatch_failed" in r.message for r in caplog.records)
    # GitHub #1206 / #2507: both rows get address_review_fired_at committed
    # after each dispatch outcome — including task1's failed one (a CwError
    # falls through to the commit). Narrowed
    # store-unchanged assertion: the on-disk snapshot is unchanged except for
    # that field, for both tasks.
    reloaded = {t.ticket_id: t for t in load_dev_queue().tasks}
    after_task1 = reloaded["GEN-1"]
    after_task2 = reloaded["GEN-2"]
    assert after_task1.address_review_fired_at is not None
    assert after_task2.address_review_fired_at is not None
    assert after_task1.model_copy(update={"address_review_fired_at": None}) == task1
    assert after_task2.model_copy(update={"address_review_fired_at": None}) == task2


def test_launched_worker_is_not_a_failed_action(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#2502 (e): a WorkerLaunchedError means the /address-review worker is
    live, so the job counts as acted and no PR_ACTION_FAILED is emitted."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _cr_task(ticket_id="GEN-2502", worktree_path=make_git_repo("launched"))
    save_dev_queue(DevQueueStore(tasks=[task]))

    def _launched_then_failed(**_kwargs: Any) -> None:
        msg = "sessions.json write failed after launch"
        raise WorkerLaunchedError(msg, session_id="sess-2502", surface_ref="00000001")

    stub_spawn.side_effect = _launched_then_failed

    with caplog.at_level("WARNING", logger="cw.reconcile.review_recipes"):
        acted = act_then_dispatch(
            _act_address_review,
            _dispatch_address_review_jobs,
            [_candidate_for(task)],
            clients=load_effective_clients(),
        )

    assert acted == ["GEN-2502"]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    assert any(
        "review_recipe_worker_launched" in r.getMessage() and r.levelname == "WARNING"
        for r in caplog.records
    )


def test_unparseable_pr_url_emits_pr_action_failed(
    tmp_config_dir: Path,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unparseable pr_url anomaly emits PR_ACTION_FAILED (not silent)."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        pr_url="not-a-github-url",
        pr_state=_pr_state(state="OPEN", attention_state="changes_requested"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    with caplog.at_level("WARNING"):
        assert (
            act_then_dispatch(
                _act_address_review,
                _dispatch_address_review_jobs,
                [_candidate_for(task)],
                clients=load_effective_clients(),
            )
            == []
        )

    assert stub_spawn.calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id


def test_missing_client_emits_pr_action_failed(
    tmp_config_dir: Path,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A row whose client is unresolvable emits PR_ACTION_FAILED (not silent)."""
    write_clients_yaml(
        ClientSpec("acme", tmp_config_dir, default_branch="main")
    )  # defines acme, not ghost
    task = _make_task(
        client="ghost",
        pr_url="https://github.com/ghost/widgets/pull/42",
        pr_state=_pr_state(state="OPEN", attention_state="changes_requested"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    with caplog.at_level("WARNING"):
        assert (
            act_then_dispatch(
                _act_address_review,
                _dispatch_address_review_jobs,
                [_candidate_for(task)],
                clients=load_effective_clients(),
            )
            == []
        )

    assert stub_spawn.calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].payload["client"] == "ghost"


def test_missing_worktree_emits_pr_action_failed(
    tmp_config_dir: Path,
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A row whose worktree_path does not exist emits PR_ACTION_FAILED."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    missing = tmp_path / "never-created"
    task = _cr_task(worktree_path=missing)
    save_dev_queue(DevQueueStore(tasks=[task]))

    with caplog.at_level("WARNING"):
        assert (
            act_then_dispatch(
                _act_address_review,
                _dispatch_address_review_jobs,
                [_candidate_for(task)],
                clients=load_effective_clients(),
            )
            == []
        )

    assert stub_spawn.calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id


def test_address_review_fires_once_per_episode(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """The address_review latch blocks a re-dispatch within the same episode
    (GitHub #1206) — mirrors test_auto_fix_ci_fires_once_per_episode."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("address-review-fires-once")
    task = _cr_task(worktree_path=worktree)
    save_dev_queue(DevQueueStore(tasks=[task]))
    candidate = _candidate_for(task)

    acted1 = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [candidate],
        clients=load_effective_clients(),
    )
    assert acted1 == [task.ticket_id]
    assert load_dev_queue().tasks[0].address_review_fired_at is not None

    # Hold the hydrated row at changes_requested across N further ticks
    # (simulating hydration lag): detect still yields a candidate every tick,
    # but the latch blocks a re-fire.
    for _ in range(5):
        acted_n = act_then_dispatch(
            _act_address_review,
            _dispatch_address_review_jobs,
            [candidate],
            clients=load_effective_clients(),
        )
        assert acted_n == []
    taken = [
        e
        for e in read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        if e.correlation_id == task.ticket_id
    ]
    assert len(taken) == 1
    assert len(stub_spawn.calls) == 1


def test_address_review_latch_clears_on_episode_end(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """The latch re-arms once pr_state leaves changes_requested (GitHub #1206)
    — mirrors test_auto_fix_ci_latch_clears_on_episode_end."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("address-review-clears-on-end")
    task = _cr_task(worktree_path=worktree)
    save_dev_queue(DevQueueStore(tasks=[task]))
    candidate = _candidate_for(task)

    assert act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [candidate],
        clients=load_effective_clients(),
    ) == [task.ticket_id]

    # Episode ends: hydration moves the PR off changes_requested.
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="ready_to_approve")
    save_dev_queue(store)

    # Clear pass runs even with zero candidates.
    assert (
        act_then_dispatch(
            _act_address_review,
            _dispatch_address_review_jobs,
            [],
            clients=load_effective_clients(),
        )
        == []
    )
    assert load_dev_queue().tasks[0].address_review_fired_at is None

    # Genuine re-entry into changes_requested fires again (episode semantics).
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(
        state="OPEN", attention_state="changes_requested"
    )
    save_dev_queue(store)
    assert act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [candidate],
        clients=load_effective_clients(),
    ) == [task.ticket_id]


# --- cross-repo dispatch guard, address_review (GitHub #1198) ---------------


def _set_origin(repo: Path, url: str) -> None:
    """Point *repo*'s ``origin`` remote at *url* (raw subprocess, no fixture)."""
    _git_sandbox.run("remote", "add", "origin", url, cwd=str(repo), text=False)


def test_repo_mismatch_emits_pr_action_failed(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """A worktree whose origin repo differs from the PR's repo skips + fails."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("repo-mismatch")
    _set_origin(worktree, "https://github.com/other/repo.git")
    task = _cr_task(worktree_path=worktree)  # pr_url -> acme/widgets
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
    )

    assert acted == []
    assert stub_spawn.calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id


def test_repo_match_dispatches_normally(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """A worktree whose origin repo matches the PR's repo dispatches normally."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("repo-match")
    _set_origin(worktree, "https://github.com/acme/widgets.git")
    task = _cr_task(worktree_path=worktree)
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert len(stub_spawn.calls) == 1
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def test_repo_unresolvable_dispatches_normally(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """A worktree with no origin remote fails open (R5) -> dispatches normally."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("repo-unresolvable")  # no origin set
    task = _cr_task(worktree_path=worktree)
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert len(stub_spawn.calls) == 1
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def test_repo_mismatch_override_dispatches_and_logs(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """cross_repo_override=True dispatches despite the mismatch and logs a WARN."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("repo-override")
    _set_origin(worktree, "https://github.com/other/repo.git")
    task = _cr_task(worktree_path=worktree, cross_repo_override=True)
    save_dev_queue(DevQueueStore(tasks=[task]))

    with caplog.at_level("WARNING"):
        acted = act_then_dispatch(
            _act_address_review,
            _dispatch_address_review_jobs,
            [_candidate_for(task)],
            clients=load_effective_clients(),
        )

    assert acted == [task.ticket_id]
    assert len(stub_spawn.calls) == 1
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    assert "review_recipe_repo_mismatch_override" in caplog.text
    assert task.ticket_id in caplog.text
    assert "pr_repo=acme/widgets" in caplog.text
    assert "client_repo=other/repo" in caplog.text


# --- RFC 0010 P4 recipes (#1099) -------------------------------------------


def _candidate(
    task: TicketTask, recipe: str, attention_state: str
) -> ReviewRecipeCandidate:
    assert task.pr_url is not None
    return ReviewRecipeCandidate(
        ticket_id=task.ticket_id,
        client=task.client,
        lane=task.lane,
        recipe=recipe,
        attention_state=attention_state,
        pr_url=task.pr_url,
        evidence={},
        session_id=task.session_id,
    )


_PR_URL = "https://github.com/acme/widgets/pull/42"


# --- auto_fix_ci -----------------------------------------------------------


def test_detect_auto_fix_ci_fires_on_ci_failing() -> None:
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="ci_failing"))
    cands = _detect_auto_fix_ci(
        [task], clients=enabling_clients_for(RECIPE_AUTO_FIX_CI), config=_config()
    )
    assert len(cands) == 1
    assert cands[0].recipe == RECIPE_AUTO_FIX_CI
    assert cands[0].attention_state == "ci_failing"


def test_detect_auto_fix_ci_master_switch_off_returns_empty() -> None:
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="ci_failing"))
    off = OrchestratorConfig()  # review_recipes_enabled False
    assert (
        _detect_auto_fix_ci(
            [task], clients=enabling_clients_for(RECIPE_AUTO_FIX_CI), config=off
        )
        == []
    )


@pytest.fixture(autouse=True)
def _forbid_nested_dispatch_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """The auto_fix_ci job requeues the row and nothing more (#1229).

    Review recipes only dispatch from inside the live dispatch loop's own tick,
    which already holds ``dispatch_loop_lock``; a nested
    ``run_dispatch_loop(once=True)`` could only raise ``DispatchLoopLockedError``
    and misreport a successful requeue as a failure. Every test in this module
    therefore runs with that entry point booby-trapped.
    """

    def _fail(**_kwargs: object) -> None:
        pytest.fail("auto_fix_ci must not run a nested dispatch tick")

    monkeypatch.setattr("cw.dispatch.run_dispatch_loop", _fail)


def test_act_auto_fix_ci_requeues_completed_row_in_place(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub #2100: a COMPLETED row is requeued in place, never a sibling add.

    This is the terminal_sibling park's exact root-cause scenario: a ticket
    whose real dev-queue row already reached COMPLETED goes ci_failing again
    (a post-merge PR, or hydration lag). The fix must mutate that same row
    (status -> PENDING, stage unchanged) rather than mint a second, PLAN-stage
    row alongside it. No dispatch tick runs (#1229): the loop picks the
    requeued row up on its next tick.
    """
    from cw.dev_queue import requeue_ticket as real_requeue_ticket

    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        status=QueueItemStatus.COMPLETED,
        pr_url=_PR_URL,
        pr_state=_pr_state(
            attention_state="ci_failing", failing_checks=["lint", "mypy"]
        ),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    def _requeue_after_event_is_durable(*args: Any, **kwargs: Any) -> Any:
        # emit-before-dispatch: PR_ACTION_TAKEN is durable before the requeue runs.
        taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        assert any(e.correlation_id == task.ticket_id for e in taken)
        return real_requeue_ticket(*args, **kwargs)

    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _requeue_after_event_is_durable)

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    # Never mints a sibling row (#2100) -- exactly one row survives, requeued
    # in place at its original stage.
    store_after = load_dev_queue()
    assert len(store_after.tasks) == 1
    after_task = store_after.tasks[0]
    assert after_task.ticket_id == task.ticket_id
    assert after_task.status == QueueItemStatus.PENDING
    assert after_task.stage == task.stage
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    # auto_fix_ci's evidence is the failing checks, not the (meaningless-here)
    # review_decision field the address_review recipe uses.
    assert taken[-1].payload["evidence_snapshot"] == {
        "failing_checks": ["lint", "mypy"]
    }
    # #2100 provenance: the row's status at fire time lands in the durably
    # recorded PR_ACTION_TAKEN payload.
    assert taken[-1].payload["queue_row_status"] == "completed"
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


@pytest.mark.parametrize("stamped", [True, False], ids=["guard-cancelled", "plain"])
def test_act_auto_fix_ci_never_uncancels_a_guard_cancelled_row(
    tmp_config_dir: Path, *, stamped: bool
) -> None:
    """#1605 R4: a closed-ticket guard cancel is reversed only by the operator."""
    from cw.dispatch_state_ticket_state import (
        TicketStateProbe,
        save_ticket_state_probes,
        ticket_state_key,
    )

    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        status=QueueItemStatus.CANCELLED,
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="ci_failing", failing_checks=["lint"]),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    if stamped:
        key = ticket_state_key(task.client, task.ticket_id, task.created_at)
        now = datetime.now(UTC)
        save_ticket_state_probes(
            "acme",
            {key: TicketStateProbe(now, closed=True, cancelled_at=now)},
            prune_to_keys=[key],
        )

    act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    after = load_dev_queue().tasks[0]
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    if stamped:
        assert after.status == QueueItemStatus.CANCELLED
        assert taken == []
        assert after.auto_fix_ci_fired_at is None
    else:
        assert after.status == QueueItemStatus.PENDING
        assert len(taken) == 1


def test_act_auto_fix_ci_existing_blocked_row_is_left_alone(
    tmp_config_dir: Path,
) -> None:
    """GitHub #2100: a row that already owns the ticket is left alone.

    BLOCKED_ON_USER (like PENDING/RUNNING/AWAITING_OPERATOR_SIGNOFF) already
    occupies the ticket -- auto_fix_ci must not add a sibling OR requeue it,
    and (#1229) runs no dispatch tick either.
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="ci_failing", failing_checks=["lint"]),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    store_before = load_dev_queue()

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert taken[-1].payload["queue_row_status"] == "blocked_on_user"
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    # The latch is the ONLY mutation this act phase makes -- no sibling row,
    # no status change on the already-parked row.
    store_after = load_dev_queue()
    assert len(store_after.tasks) == 1
    after_task = store_after.tasks[0]
    assert (
        after_task.model_copy(update={"auto_fix_ci_fired_at": None})
        == store_before.tasks[0]
    )


def test_act_auto_fix_ci_succeeds_while_the_dispatch_loop_lock_is_held(
    tmp_config_dir: Path,
) -> None:
    """The requeue succeeds, silently, while the dispatch-loop lock is held (#1229).

    Uses the REAL ``dispatch_loop_lock`` file, held via a raw fd exactly as the
    live loop holds it while its tick calls ``reconcile()`` (fcntl.flock is
    per-open-file-description, so this denies a second acquisition even from
    this same test process). Before the nested tick was dropped, this exact
    situation made ``_dispatch_auto_fix_ci`` report a successful requeue as a
    lock-contention ``PR_ACTION_FAILED`` (#2100). Now no tick is attempted, so
    the job reports success and the held loop picks the row up on its own next
    tick.
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        status=QueueItemStatus.COMPLETED,
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="ci_failing", failing_checks=["lint"]),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    lock_path = dispatch_loop_lock_file()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch(exist_ok=True)
    fd = lock_path.open("r+")
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        acted = act_then_dispatch(
            _act_auto_fix_ci,
            _dispatch_auto_fix_ci_jobs,
            [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
            clients=load_effective_clients(),
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()

    assert acted == [task.ticket_id]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    # The row was requeued to PENDING in place; never mints a sibling.
    store_after = load_dev_queue()
    assert len(store_after.tasks) == 1
    after_task = store_after.tasks[0]
    assert after_task.status == QueueItemStatus.PENDING
    assert after_task.auto_fix_ci_fired_at is not None


def test_act_auto_fix_ci_stale_row_silent_skip(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    # Re-loaded row is no longer ci_failing -> silent skip.
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state="ready_to_approve")
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    called: list[Any] = []
    monkeypatch.setattr("cw.dev_queue.add_ticket", lambda t: called.append(t) or True)

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == []
    assert called == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def test_act_auto_fix_ci_requeue_raises_emits_pr_action_failed(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """GitHub #2100: a requeue_ticket failure corrects via PR_ACTION_FAILED.

    Mirrors the old add_ticket-raises coverage, updated for the row-mutation
    call this recipe now makes for a terminal row.
    """
    from cw.exceptions import RequeueStateError

    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        status=QueueItemStatus.COMPLETED,
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="ci_failing"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    row_gone_msg = "row moved on"

    def _boom(*_args: object, **_kwargs: object) -> dict[str, str | bool | int]:
        raise RequeueStateError(row_gone_msg)

    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _boom)

    with caplog.at_level("WARNING"):
        acted = act_then_dispatch(
            _act_auto_fix_ci,
            _dispatch_auto_fix_ci_jobs,
            [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
            clients=load_effective_clients(),
        )

    assert acted == []
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert any(e.correlation_id == task.ticket_id for e in taken)
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id
    assert "row moved on" in failed[0].payload["error"]
    # No sibling minted despite the failure -- the row is untouched, still
    # COMPLETED (the mocked requeue_ticket never actually mutated it).
    store_after = load_dev_queue()
    assert len(store_after.tasks) == 1
    assert store_after.tasks[0].status == QueueItemStatus.COMPLETED


def _raise_live_session(
    *_args: object, **_kwargs: object
) -> dict[str, str | bool | int]:
    from cw.exceptions import RequeueLiveSessionError

    msg = "Cannot requeue: a session for this ticket is live: 'stray1'"
    raise RequeueLiveSessionError(msg, session_ids=("stray1",))


def _seed_ci_failing_completed_row(tmp_config_dir: Path) -> TicketTask:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        status=QueueItemStatus.COMPLETED,
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="ci_failing"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    return task


def test_auto_fix_ci_live_session_refusal_leaves_latch_armed(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2275 / #2507: a live-session refusal is transient, so the one-shot
    latch is never stamped and PR_ACTION_FAILED carries a distinguishable
    reason."""
    task = _seed_ci_failing_completed_row(tmp_config_dir)
    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _raise_live_session)

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == []
    assert load_dev_queue().tasks[0].auto_fix_ci_fired_at is None
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].payload["redispatch_mode"] == "skipped_live_session"
    assert failed[0].payload["live_session_ids"] == ["stray1"]
    assert "stray1" in failed[0].payload["error"]


def test_auto_fix_ci_roster_unreadable_refusal_leaves_latch_armed(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2275 review round 1 / #2507: an unreadable roster refuses through the
    real requeue_ticket guard, never stamps the latch (as a live-session
    refusal does not), and tags PR_ACTION_FAILED with a distinct reason."""
    from cw.native_daemon import FakeNativeDaemonClient

    task = _seed_ci_failing_completed_row(tmp_config_dir)
    roster = FakeNativeDaemonClient()
    roster.roster_unreadable = True
    monkeypatch.setattr(
        "cw.dev_queue.requeue.core.get_native_daemon_client", lambda: roster
    )

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == []
    row = load_dev_queue().tasks[0]
    assert row.auto_fix_ci_fired_at is None
    assert row.status == QueueItemStatus.COMPLETED
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].payload["redispatch_mode"] == "skipped_roster_unreadable"
    assert failed[0].payload["live_session_ids"] == []
    assert (
        f"daemon roster unreadable at {roster.roster_path};"
        f" cannot rule out a live session for #{task.ticket_id}"
    ) in failed[0].payload["error"]


def test_auto_fix_ci_fires_again_after_live_session_refusal(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2275 / #2507: the never-stamped latch leaves the row armed, so the next
    tick genuinely fires it."""
    task = _seed_ci_failing_completed_row(tmp_config_dir)
    candidate = _candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")
    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _raise_live_session)

    first = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [candidate],
        clients=load_effective_clients(),
    )
    assert first == []

    requeued: list[str] = []

    def _requeue_ok(ticket_id: str, *_a: object, **_kw: object) -> dict[str, object]:
        requeued.append(ticket_id)
        return {"from_completed_applied": True}

    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _requeue_ok)

    second = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [candidate],
        clients=load_effective_clients(),
    )

    assert second == [task.ticket_id]
    assert requeued == [task.ticket_id]
    assert load_dev_queue().tasks[0].auto_fix_ci_fired_at is not None


def test_auto_fix_ci_non_live_session_cwerror_still_latches(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2275 non-interference: any other CwError keeps the latch stamped."""
    from cw.exceptions import RequeueStateError

    task = _seed_ci_failing_completed_row(tmp_config_dir)
    row_gone_msg = "row moved on"

    def _boom(*_args: object, **_kwargs: object) -> dict[str, str | bool | int]:
        raise RequeueStateError(row_gone_msg)

    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _boom)

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == []
    assert load_dev_queue().tasks[0].auto_fix_ci_fired_at is not None
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert "redispatch_mode" not in failed[0].payload
    assert "live_session_ids" not in failed[0].payload


# --- #2507: the latch commits after the dispatch outcome --------------------


class _HardKill(BaseException):
    """Stands in for a SIGKILL/OOM: not an Exception, so nothing isolates it."""


_LATCH_STAMP = datetime(2026, 11, 8, 12, 0, tzinfo=UTC)

_ACT_AND_DISPATCH: dict[str, tuple[Any, Any]] = {
    RECIPE_ADDRESS_REVIEW: (_act_address_review, _dispatch_address_review_jobs),
    RECIPE_AUTO_FIX_CI: (_act_auto_fix_ci, _dispatch_auto_fix_ci_jobs),
}


def _seed_recipe_row(
    recipe: str,
    tmp_config_dir: Path,
    make_git_repo: Any,
    *,
    ticket_id: str = "GEN-1",
    number: int = 42,
    status: QueueItemStatus = QueueItemStatus.COMPLETED,
) -> tuple[TicketTask, ReviewRecipeCandidate]:
    """Seed one dispatchable row for *recipe* and return it with its candidate.

    address_review gets a real worktree; auto_fix_ci gets a *status* row
    (COMPLETED by default, so its dispatch is a real in-place requeue).
    Appends to any rows already in the queue.
    """
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    pr_url = f"https://github.com/acme/widgets/pull/{number}"
    if recipe == RECIPE_ADDRESS_REVIEW:
        task = _cr_task(
            ticket_id=ticket_id,
            pr_url=pr_url,
            review_recipes={RECIPE_ADDRESS_REVIEW: True},
            worktree_path=make_git_repo(f"latch-{ticket_id}"),
        )
        candidate = _candidate_for(task)
    else:
        task = _make_task(
            ticket_id=ticket_id,
            status=status,
            pr_url=pr_url,
            review_recipes={RECIPE_AUTO_FIX_CI: True},
            pr_state=_pr_state(attention_state="ci_failing"),
        )
        candidate = _candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")
    store = load_dev_queue()
    store.tasks.append(task)
    save_dev_queue(store)
    return task, candidate


def _act(
    recipe: str,
    candidates: list[ReviewRecipeCandidate],
    **kwargs: Any,
) -> list[Any]:
    """Run only *recipe*'s act phase (the "kill before dispatch" step)."""
    act, _dispatch = _ACT_AND_DISPATCH[recipe]
    clients = load_effective_clients()
    kwargs.setdefault("repo_slugs", capture_repo_slugs(candidates, clients=clients))
    jobs: list[Any] = act(candidates, clients=clients, **kwargs)
    return jobs


def _dispatch(recipe: str, jobs: list[Any]) -> list[str]:
    _act_fn, dispatch = _ACT_AND_DISPATCH[recipe]
    acted: list[str] = dispatch(jobs)
    return acted


def _latch(recipe: str, ticket_id: str = "GEN-1") -> datetime | None:
    rows = {t.ticket_id: t for t in load_dev_queue().tasks}
    return RECIPE_FIRED_AT_GETTERS[recipe](rows[ticket_id])


def _events(event_type: OrchestratorEventType) -> list[Any]:
    return read_events(event_types=[event_type])


def _set_auto_fix_ci_fired(task: TicketTask, at: datetime) -> None:
    task.auto_fix_ci_fired_at = at


@pytest.mark.parametrize("recipe", [RECIPE_ADDRESS_REVIEW, RECIPE_AUTO_FIX_CI])
def test_act_phase_emits_but_does_not_stamp_the_latch(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    recipe: str,
) -> None:
    """#2507: the act emits PR_ACTION_TAKEN and leaves the latch armed; the
    dispatch commits it to the job's prepare-time ``fired_at``."""
    _task, candidate = _seed_recipe_row(recipe, tmp_config_dir, make_git_repo)

    with freeze_time(_LATCH_STAMP):
        jobs = _act(recipe, [candidate])

        assert len(jobs) == 1
        assert len(_events(OrchestratorEventType.PR_ACTION_TAKEN)) == 1
        assert _latch(recipe) is None

        assert _dispatch(recipe, jobs) == ["GEN-1"]

    assert jobs[0].fired_at == _LATCH_STAMP
    assert _latch(recipe) == _LATCH_STAMP


@pytest.mark.parametrize("recipe", [RECIPE_ADDRESS_REVIEW, RECIPE_AUTO_FIX_CI])
def test_kill_between_act_and_dispatch_refires_next_tick(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    recipe: str,
) -> None:
    """#2507: a process killed after the act but before the dispatch loses
    nothing -- the next tick's act re-fires the same job."""
    _task, candidate = _seed_recipe_row(recipe, tmp_config_dir, make_git_repo)

    first = _act(recipe, [candidate])  # the process dies here
    second = _act(recipe, [candidate])

    assert len(first) == len(second) == 1
    assert len(_events(OrchestratorEventType.PR_ACTION_TAKEN)) == 2
    assert _events(OrchestratorEventType.PR_ACTION_FAILED) == []

    assert _dispatch(recipe, second) == ["GEN-1"]
    assert _latch(recipe) is not None
    assert _act(recipe, [candidate]) == []
    if recipe == RECIPE_ADDRESS_REVIEW:
        assert len(stub_spawn.calls) == 1
    else:
        assert load_dev_queue().tasks[0].status is QueueItemStatus.PENDING


def test_auto_fix_ci_retry_after_kill_is_idempotent(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2507: the first attempt requeues the COMPLETED row and dies before the
    commit; the retry sees the row PENDING and takes the no-op path, so the
    row is not requeued twice."""
    from cw.dev_queue import requeue_ticket as real_requeue_ticket

    _task, candidate = _seed_recipe_row(
        RECIPE_AUTO_FIX_CI, tmp_config_dir, make_git_repo
    )
    requeues: list[str] = []

    def _counting_requeue(ticket_id: str, *args: Any, **kwargs: Any) -> Any:
        requeues.append(ticket_id)
        return real_requeue_ticket(ticket_id, *args, **kwargs)

    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _counting_requeue)

    def _killed(*_args: object, **_kwargs: object) -> bool:
        raise _HardKill

    real_commit = _shared._commit_fired_latch
    monkeypatch.setattr(
        "cw.reconcile.review_recipes.auto_fix_ci._commit_fired_latch", _killed
    )
    first = _act(RECIPE_AUTO_FIX_CI, [candidate])
    with pytest.raises(_HardKill):
        _dispatch(RECIPE_AUTO_FIX_CI, first)
    assert load_dev_queue().tasks[0].status is QueueItemStatus.PENDING
    assert _latch(RECIPE_AUTO_FIX_CI) is None

    monkeypatch.setattr(
        "cw.reconcile.review_recipes.auto_fix_ci._commit_fired_latch", real_commit
    )
    retry = _act(RECIPE_AUTO_FIX_CI, [candidate])
    assert _dispatch(RECIPE_AUTO_FIX_CI, retry) == ["GEN-1"]

    assert requeues == ["GEN-1"]
    assert retry[0].payload_base["redispatch_mode"] == "noop_existing_row"
    assert _latch(RECIPE_AUTO_FIX_CI) is not None


def _spawn_outcome(outcome: str) -> Callable[..., None] | None:
    def _launched(**_kwargs: Any) -> None:
        msg = "sessions.json write failed after launch"
        raise WorkerLaunchedError(msg, session_id="sess-1", surface_ref="00000001")

    def _cw_error(**_kwargs: Any) -> None:
        msg = "daemon refused the spawn"
        raise CwError(msg)

    def _os_error(**kwargs: Any) -> None:
        if kwargs["ticket_id"] == "GEN-1":
            msg = "no space left on device"
            raise OSError(msg)

    return {
        "success": None,
        "worker_launched": _launched,
        "cw_error": _cw_error,
        "os_error": _os_error,
    }[outcome]


@pytest.mark.parametrize(
    ("outcome", "acted", "failed"),
    [
        ("success", ["GEN-1", "GEN-2"], []),
        ("worker_launched", ["GEN-1", "GEN-2"], []),
        ("cw_error", [], ["GEN-1", "GEN-2"]),
        ("os_error", ["GEN-2"], ["GEN-1"]),
    ],
)
def test_commit_outcome_table_address_review(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    outcome: str,
    acted: list[str],
    failed: list[str],
) -> None:
    """#2507: every decided address_review outcome commits the latch. The
    OSError case (GEN-1 only) is isolated by ``_run_isolated`` (#1229):
    PR_ACTION_FAILED is recorded, the latch still commits, and the sibling
    still dispatches."""
    _t1, c1 = _seed_recipe_row(RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo)
    _t2, c2 = _seed_recipe_row(
        RECIPE_ADDRESS_REVIEW,
        tmp_config_dir,
        make_git_repo,
        ticket_id="GEN-2",
        number=43,
    )
    jobs = _act(RECIPE_ADDRESS_REVIEW, [c1, c2])
    stub_spawn.side_effect = _spawn_outcome(outcome)

    assert _dispatch(RECIPE_ADDRESS_REVIEW, jobs) == acted

    assert [
        e.correlation_id for e in _events(OrchestratorEventType.PR_ACTION_FAILED)
    ] == failed
    assert _latch(RECIPE_ADDRESS_REVIEW, "GEN-1") is not None
    assert _latch(RECIPE_ADDRESS_REVIEW, "GEN-2") is not None


@pytest.mark.parametrize(
    ("outcome", "latched"),
    [
        ("requeued", True),
        ("noop_running", True),
        ("cw_error", True),
        ("os_error", True),
        ("live_session", False),
        ("roster_unreadable", False),
    ],
)
def test_commit_outcome_table_auto_fix_ci(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    latched: bool,
) -> None:
    """#2507: auto_fix_ci commits on a requeue, the RUNNING-row no-op and a
    plain CwError; a live-session or unreadable-roster refusal (#2275) never
    stamps, so the next tick retries. An unexpected ``OSError`` is isolated by
    ``_run_isolated`` (#1229): one PR_ACTION_FAILED, and its *settle* hook
    still commits the latch (a crashed dispatch latches)."""
    from cw.exceptions import RequeueRosterUnreadableError, RequeueStateError

    status = (
        QueueItemStatus.RUNNING
        if outcome == "noop_running"
        else QueueItemStatus.COMPLETED
    )
    _task, candidate = _seed_recipe_row(
        RECIPE_AUTO_FIX_CI, tmp_config_dir, make_git_repo, status=status
    )

    def _state_error(*_a: object, **_kw: object) -> dict[str, str | bool | int]:
        msg = "row moved on"
        raise RequeueStateError(msg)

    def _roster_unreadable(*_a: object, **_kw: object) -> dict[str, str | bool | int]:
        msg = "daemon roster unreadable"
        raise RequeueRosterUnreadableError(msg, roster_path=tmp_config_dir / "roster")

    def _os_error(*_a: object, **_kw: object) -> dict[str, str | bool | int]:
        msg = "no space left on device"
        raise OSError(msg)

    raisers = {
        "cw_error": _state_error,
        "os_error": _os_error,
        "live_session": _raise_live_session,
        "roster_unreadable": _roster_unreadable,
    }
    if outcome in raisers:
        monkeypatch.setattr("cw.dev_queue.requeue_ticket", raisers[outcome])

    _dispatch(RECIPE_AUTO_FIX_CI, _act(RECIPE_AUTO_FIX_CI, [candidate]))

    assert (_latch(RECIPE_AUTO_FIX_CI) is not None) is latched
    if outcome == "os_error":
        assert len(_events(OrchestratorEventType.PR_ACTION_FAILED)) == 1


@pytest.mark.parametrize("exc_type", [KeyboardInterrupt, SystemExit])
def test_interrupt_mid_drain_abandons_remaining_jobs_unlatched(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
    exc_type: type[BaseException],
) -> None:
    """#2507 shutdown rule: an interrupt mid-drain propagates at once. The
    in-flight job and every unattempted one stay armed, no PR_ACTION_FAILED
    is recorded, and one WARNING names them."""
    _t1, c1 = _seed_recipe_row(RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo)
    _t2, c2 = _seed_recipe_row(
        RECIPE_ADDRESS_REVIEW,
        tmp_config_dir,
        make_git_repo,
        ticket_id="GEN-2",
        number=43,
    )
    jobs = _act(RECIPE_ADDRESS_REVIEW, [c1, c2])
    stub_spawn.side_effect = interrupting_spawn(exc_type)

    with (
        caplog.at_level("WARNING", logger="cw.reconcile.review_recipes"),
        pytest.raises(exc_type),
    ):
        _dispatch(RECIPE_ADDRESS_REVIEW, jobs)

    assert len(stub_spawn.calls) == 1
    assert _latch(RECIPE_ADDRESS_REVIEW, "GEN-1") is None
    assert _latch(RECIPE_ADDRESS_REVIEW, "GEN-2") is None
    assert _events(OrchestratorEventType.PR_ACTION_FAILED) == []
    assert "review_recipe_dispatch_interrupted tickets=['GEN-1', 'GEN-2']" in (
        caplog.text
    )


def test_interrupt_on_a_later_job_keeps_the_earlier_latch(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#2507: an address_review job that completed keeps its committed latch
    when the auto_fix_ci job after it is interrupted."""
    _t1, c1 = _seed_recipe_row(RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo)
    _t2, c2 = _seed_recipe_row(
        RECIPE_AUTO_FIX_CI, tmp_config_dir, make_git_repo, ticket_id="GEN-2"
    )
    sink = DeferredReviewDispatch(
        address_review=_act(RECIPE_ADDRESS_REVIEW, [c1]),
        auto_fix_ci=_act(RECIPE_AUTO_FIX_CI, [c2]),
    )

    def _interrupt(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("cw.dev_queue.requeue_ticket", _interrupt)

    with (
        caplog.at_level("WARNING", logger="cw.reconcile.review_recipes"),
        pytest.raises(KeyboardInterrupt),
    ):
        dispatch_deferred_review_jobs(sink)

    assert _latch(RECIPE_ADDRESS_REVIEW, "GEN-1") is not None
    assert _latch(RECIPE_AUTO_FIX_CI, "GEN-2") is None
    assert "review_recipe_dispatch_interrupted tickets=['GEN-2']" in caplog.text


def _undecodable_queue() -> DevQueueStore:
    """A dev-queue read that fails the way a corrupt file does: a
    ``UnicodeDecodeError`` (a ``ValueError``, not an ``OSError``)."""
    encoding = "utf-8"
    reason = "invalid start byte"
    raise UnicodeDecodeError(encoding, b"\xff", 0, 1, reason)


class TestCommitFiredLatch:
    """#2507: ``_commit_fired_latch`` is a compare-and-set under its own lock."""

    @staticmethod
    def _commit() -> bool:
        committed: bool = _shared._commit_fired_latch(
            ticket_id="GEN-1",
            client="acme",
            recipe=RECIPE_AUTO_FIX_CI,
            fired_at=_LATCH_STAMP,
            set_fired_at=_set_auto_fix_ci_fired,
        )
        return committed

    @staticmethod
    def _skipped(caplog: pytest.LogCaptureFixture, reason: str) -> bool:
        return (
            "review_recipe_latch_commit_skipped ticket=GEN-1 client=acme"
            f" recipe=auto_fix_ci reason={reason}"
        ) in caplog.text

    def test_stamps_when_armed(self, tmp_config_dir: Path) -> None:
        _seed_ci_failing_completed_row(tmp_config_dir)

        assert self._commit() is True
        assert _latch(RECIPE_AUTO_FIX_CI) == _LATCH_STAMP

    def test_row_vanished_returns_false(
        self, tmp_config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        save_dev_queue(DevQueueStore(tasks=[]))

        with caplog.at_level("INFO", logger="cw.reconcile.review_recipes"):
            assert self._commit() is False

        assert load_dev_queue().tasks == []
        assert self._skipped(caplog, "row_vanished")

    def test_attention_moved_returns_false(
        self, tmp_config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _seed_ci_failing_completed_row(tmp_config_dir)
        store = load_dev_queue()
        store.tasks[0].pr_state = _pr_state(attention_state="ready_to_approve")
        save_dev_queue(store)

        with caplog.at_level("INFO", logger="cw.reconcile.review_recipes"):
            assert self._commit() is False

        assert _latch(RECIPE_AUTO_FIX_CI) is None
        assert self._skipped(caplog, "attention_moved")

    def test_concurrently_set_latch_is_left_untouched(
        self, tmp_config_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _seed_ci_failing_completed_row(tmp_config_dir)
        other_stamp = datetime(2031, 1, 1, tzinfo=UTC)
        store = load_dev_queue()
        store.tasks[0].auto_fix_ci_fired_at = other_stamp
        save_dev_queue(store)

        with caplog.at_level("INFO", logger="cw.reconcile.review_recipes"):
            assert self._commit() is False

        assert _latch(RECIPE_AUTO_FIX_CI) == other_stamp
        assert self._skipped(caplog, "latch_changed")

    def test_load_failure_is_logged_and_swallowed(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _seed_ci_failing_completed_row(tmp_config_dir)

        def _boom() -> DevQueueStore:
            msg = "dev-queue unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.reconcile.review_recipes._shared.load_dev_queue", _boom)

        with caplog.at_level("ERROR", logger="cw.reconcile.review_recipes"):
            assert self._commit() is False

        assert (
            "review_recipe_latch_commit_failed ticket=GEN-1 client=acme"
            " recipe=auto_fix_ci"
        ) in caplog.text

    def test_undecodable_queue_is_logged_and_swallowed(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A ``UnicodeDecodeError`` (a ``ValueError``, not an ``OSError``) from
        the dev-queue read is part of the non-raising contract."""
        _seed_ci_failing_completed_row(tmp_config_dir)

        monkeypatch.setattr(
            "cw.reconcile.review_recipes._shared.load_dev_queue", _undecodable_queue
        )

        with caplog.at_level("ERROR", logger="cw.reconcile.review_recipes"):
            assert self._commit() is False

        assert _latch(RECIPE_AUTO_FIX_CI) is None
        assert (
            "review_recipe_latch_commit_failed ticket=GEN-1 client=acme"
            " recipe=auto_fix_ci"
        ) in caplog.text

    def test_undecodable_queue_after_a_spawn_is_not_a_failed_action(
        self,
        tmp_config_dir: Path,
        make_git_repo: Any,
        stub_spawn: _SpawnRecorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The worker spawned; a commit that hits a ``UnicodeDecodeError`` must
        not record PR_ACTION_FAILED, must still report the ticket as acted, and
        must not abandon the sibling job in the same drain."""
        _t1, c1 = _seed_recipe_row(RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo)
        _t2, c2 = _seed_recipe_row(
            RECIPE_ADDRESS_REVIEW,
            tmp_config_dir,
            make_git_repo,
            ticket_id="GEN-2",
            number=43,
        )
        jobs = _act(RECIPE_ADDRESS_REVIEW, [c1, c2])

        real_load = _shared.load_dev_queue
        monkeypatch.setattr(_shared, "load_dev_queue", _undecodable_queue)

        assert _dispatch(RECIPE_ADDRESS_REVIEW, jobs) == ["GEN-1", "GEN-2"]

        assert len(stub_spawn.calls) == 2
        assert _events(OrchestratorEventType.PR_ACTION_FAILED) == []
        monkeypatch.setattr(_shared, "load_dev_queue", real_load)
        assert _latch(RECIPE_ADDRESS_REVIEW, "GEN-1") is None
        assert _latch(RECIPE_ADDRESS_REVIEW, "GEN-2") is None

    def test_save_failure_after_a_spawn_is_not_a_failed_action(
        self,
        tmp_config_dir: Path,
        make_git_repo: Any,
        stub_spawn: _SpawnRecorder,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A commit that cannot save leaves the latch armed for a retry and is
        never misreported as PR_ACTION_FAILED: the worker did spawn."""
        _task, candidate = _seed_recipe_row(
            RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo
        )
        jobs = _act(RECIPE_ADDRESS_REVIEW, [candidate])

        def _boom(_store: DevQueueStore) -> None:
            msg = "permission denied"
            raise OSError(msg)

        monkeypatch.setattr("cw.reconcile.review_recipes._shared.save_dev_queue", _boom)

        with caplog.at_level("ERROR", logger="cw.reconcile.review_recipes"):
            assert _dispatch(RECIPE_ADDRESS_REVIEW, jobs) == ["GEN-1"]

        assert _events(OrchestratorEventType.PR_ACTION_FAILED) == []
        assert _latch(RECIPE_ADDRESS_REVIEW) is None
        assert (
            "review_recipe_latch_commit_failed ticket=GEN-1 client=acme"
            " recipe=address_review"
        ) in caplog.text


def test_episode_ended_between_prepare_and_commit_does_not_latch(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#2507: the commit re-checks the trigger state, so an episode that ended
    between the act and the commit is not re-latched."""
    _task, candidate = _seed_recipe_row(
        RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo
    )
    jobs = _act(RECIPE_ADDRESS_REVIEW, [candidate])
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="ready_to_approve")
    save_dev_queue(store)

    assert _dispatch(RECIPE_ADDRESS_REVIEW, jobs) == ["GEN-1"]
    assert _latch(RECIPE_ADDRESS_REVIEW) is None


# --- #2507: the per-window repeat-fire bound -------------------------------


def _bound_line(recipe: str, count: int) -> str:
    return (
        f"review_recipe_repeat_fire_bound ticket=GEN-1 client=acme recipe={recipe}"
        f" count={count} threshold=5 window_minutes=20"
    )


@pytest.mark.parametrize("recipe", [RECIPE_ADDRESS_REVIEW, RECIPE_AUTO_FIX_CI])
def test_repeat_fire_bound_skips_without_emitting_or_stamping(
    tmp_config_dir: Path,
    make_git_repo: Any,
    caplog: pytest.LogCaptureFixture,
    recipe: str,
) -> None:
    _task, candidate = _seed_recipe_row(recipe, tmp_config_dir, make_git_repo)

    with caplog.at_level("INFO", logger="cw.reconcile.review_recipes"):
        jobs = _act(
            recipe,
            [candidate],
            config=_config(),
            repeat_fire_counts={("acme", "GEN-1", recipe): 5},
        )

    assert jobs == []
    assert _events(OrchestratorEventType.PR_ACTION_TAKEN) == []
    assert _events(OrchestratorEventType.SESSION_NEEDS_ATTENTION) == []
    assert _events(OrchestratorEventType.PR_ACTION_FAILED) == []
    assert _latch(recipe) is None
    assert _bound_line(recipe, 5) in caplog.text


@pytest.mark.parametrize("recipe", [RECIPE_ADDRESS_REVIEW, RECIPE_AUTO_FIX_CI])
def test_repeat_fire_bound_allows_the_crossing_fire(
    tmp_config_dir: Path, make_git_repo: Any, recipe: str
) -> None:
    _task, candidate = _seed_recipe_row(recipe, tmp_config_dir, make_git_repo)

    jobs = _act(
        recipe,
        [candidate],
        config=_config(),
        repeat_fire_counts={("acme", "GEN-1", recipe): 4},
    )

    assert len(jobs) == 1
    assert len(_events(OrchestratorEventType.PR_ACTION_TAKEN)) == 1
    attn = _events(OrchestratorEventType.SESSION_NEEDS_ATTENTION)
    assert [e.payload["repeat_fire_count"] for e in attn] == [5]


def test_repeat_fire_bound_is_keyed_per_client_ticket_and_recipe(
    tmp_config_dir: Path, make_git_repo: Any
) -> None:
    _task, candidate = _seed_recipe_row(
        RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo
    )

    jobs = _act(
        RECIPE_ADDRESS_REVIEW,
        [candidate],
        config=_config(),
        repeat_fire_counts={
            ("widgetco", "GEN-1", RECIPE_ADDRESS_REVIEW): 5,
            ("acme", "GEN-9", RECIPE_ADDRESS_REVIEW): 5,
            ("acme", "GEN-1", RECIPE_AUTO_FIX_CI): 5,
        },
    )

    assert len(jobs) == 1


@pytest.mark.parametrize("missing", ["config", "counts"])
def test_repeat_fire_bound_inactive_without_config_or_counts(
    tmp_config_dir: Path, make_git_repo: Any, missing: str
) -> None:
    """A direct ``_act_*`` call without the tick's wiring keeps firing, even
    with 10 prior PR_ACTION_TAKEN events in the inbox."""
    _task, candidate = _seed_recipe_row(
        RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo
    )
    for _ in range(10):
        _record_taken("GEN-1", RECIPE_ADDRESS_REVIEW)
    counts = {("acme", "GEN-1", RECIPE_ADDRESS_REVIEW): 10}

    jobs = _act(
        RECIPE_ADDRESS_REVIEW,
        [candidate],
        config=None if missing == "config" else _config(),
        repeat_fire_counts=None if missing == "counts" else counts,
    )

    assert len(jobs) == 1


def test_non_positive_threshold_disables_the_bound(
    tmp_config_dir: Path, make_git_repo: Any
) -> None:
    _task, candidate = _seed_recipe_row(
        RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo
    )

    jobs = _act(
        RECIPE_ADDRESS_REVIEW,
        [candidate],
        config=_config(review_recipe_repeat_fire_threshold=0),
        repeat_fire_counts={("acme", "GEN-1", RECIPE_ADDRESS_REVIEW): 50},
    )

    assert len(jobs) == 1
    assert _events(OrchestratorEventType.SESSION_NEEDS_ATTENTION) == []


def test_bound_is_inactive_when_the_inbox_is_unreadable_documented_limitation(
    tmp_config_dir: Path, make_git_repo: Any
) -> None:
    """Documented fail-open (#2507): an interior corrupt inbox line makes the
    counts read as ``{}`` while PR_ACTION_TAKEN appends keep landing, so the
    bound is off for the duration of the corruption."""
    from cw.events import inbox_path

    _task, candidate = _seed_recipe_row(
        RECIPE_ADDRESS_REVIEW, tmp_config_dir, make_git_repo
    )
    inbox = inbox_path()
    inbox.parent.mkdir(parents=True, exist_ok=True)
    inbox.write_text("{not json\n")
    for _ in range(10):
        _record_taken("GEN-1", RECIPE_ADDRESS_REVIEW)
    counts = _real_detect_repeat_fire_counts(config=_config())

    jobs = _act(
        RECIPE_ADDRESS_REVIEW,
        [candidate],
        config=_config(),
        repeat_fire_counts=counts,
    )

    assert counts == {}
    assert len(jobs) == 1


def test_auto_fix_ci_fires_once_per_episode(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="ci_failing"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    candidate = _candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")

    acted1 = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [candidate],
        clients=load_effective_clients(),
    )
    assert acted1 == [task.ticket_id]
    assert load_dev_queue().tasks[0].auto_fix_ci_fired_at is not None

    # Hold the hydrated row at ci_failing across N further ticks (simulating
    # hydration lag, per the ticket's acceptance criterion): detect still
    # yields a candidate every tick, but the latch blocks a re-fire.
    for _ in range(5):
        acted_n = act_then_dispatch(
            _act_auto_fix_ci,
            _dispatch_auto_fix_ci_jobs,
            [candidate],
            clients=load_effective_clients(),
        )
        assert acted_n == []
    taken = [
        e
        for e in read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        if e.correlation_id == task.ticket_id
    ]
    assert len(taken) == 1


def test_auto_fix_ci_latch_clears_on_episode_end(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="ci_failing"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    candidate = _candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")

    assert act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [candidate],
        clients=load_effective_clients(),
    ) == [task.ticket_id]

    # Episode ends: hydration moves the PR off ci_failing.
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="ready_to_approve")
    save_dev_queue(store)

    # Clear pass runs even with zero candidates.
    assert (
        act_then_dispatch(
            _act_auto_fix_ci,
            _dispatch_auto_fix_ci_jobs,
            [],
            clients=load_effective_clients(),
        )
        == []
    )
    assert load_dev_queue().tasks[0].auto_fix_ci_fired_at is None

    # Genuine re-entry into ci_failing fires again (episode semantics).
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="ci_failing")
    save_dev_queue(store)
    assert act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [candidate],
        clients=load_effective_clients(),
    ) == [task.ticket_id]


# --- cross-repo dispatch guard, auto_fix_ci (GitHub #1198) ------------------


def _acme_workspace_repo(make_git_repo: Any, remote_url: str) -> Path:
    """Write clients.yaml whose acme workspace_path is a git repo with *remote_url*.

    Unlike the plain acme client (which points at a non-git dir), the
    auto_fix_ci guard resolves the client's ``workspace_path`` origin remote,
    so it needs a real repo with a settable origin. Returns the repo path.
    """
    repo = make_git_repo("acme-ws")
    _set_origin(repo, remote_url)
    write_clients_yaml(ClientSpec("acme", repo, default_branch="main"))
    return repo


def test_auto_fix_ci_repo_mismatch_emits_pr_action_failed(
    tmp_config_dir: Path, make_git_repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Client workspace repo != PR repo -> skip + PR_ACTION_FAILED, no dispatch."""
    _acme_workspace_repo(make_git_repo, "https://github.com/other/repo.git")
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="ci_failing"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    monkeypatch.setattr(
        "cw.dev_queue.add_ticket",
        lambda _t: pytest.fail("no re-dispatch on repo mismatch"),
    )

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id


def test_auto_fix_ci_repo_match_dispatches_normally(
    tmp_config_dir: Path, make_git_repo: Any
) -> None:
    """Client workspace repo == PR repo -> re-dispatch proceeds as today."""
    _acme_workspace_repo(make_git_repo, "https://github.com/acme/widgets.git")
    task = _make_task(
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="ci_failing", failing_checks=["lint"]),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    # No sibling minted (#2100) -- the (default BLOCKED_ON_USER) row already
    # owns the ticket, so the guard's success path leaves it alone.
    assert len(load_dev_queue().tasks) == 1


def test_auto_fix_ci_repo_mismatch_override_dispatches_and_logs(
    tmp_config_dir: Path,
    make_git_repo: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """cross_repo_override=True re-dispatches despite the mismatch and logs WARN."""
    _acme_workspace_repo(make_git_repo, "https://github.com/other/repo.git")
    task = _make_task(
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="ci_failing"),
        cross_repo_override=True,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    with caplog.at_level("WARNING"):
        acted = act_then_dispatch(
            _act_auto_fix_ci,
            _dispatch_auto_fix_ci_jobs,
            [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
            clients=load_effective_clients(),
        )

    assert acted == [task.ticket_id]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    assert "review_recipe_repo_mismatch_override" in caplog.text
    assert task.ticket_id in caplog.text
    assert "pr_repo=acme/widgets" in caplog.text
    assert "client_repo=other/repo" in caplog.text


def test_auto_fix_ci_unparseable_pr_url_fails_open(
    tmp_config_dir: Path, make_git_repo: Any
) -> None:
    """An unparseable pr_url fails open (no mismatch) -> re-dispatch proceeds."""
    _acme_workspace_repo(make_git_repo, "https://github.com/other/repo.git")
    task = _make_task(
        pr_url="https://example.com/not-a-pr",
        pr_state=_pr_state(attention_state="ci_failing"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def test_auto_fix_ci_unresolvable_client_fails_open(tmp_config_dir: Path) -> None:
    """A client absent from the clients dict fails open -> re-dispatch proceeds."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="ci_failing"))
    save_dev_queue(DevQueueStore(tasks=[task]))

    # clients={} -> client_cfg is None -> guard fails open, dispatch proceeds.
    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients={},
    )

    assert acted == [task.ticket_id]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


# --- repo slugs pre-resolved before sessions_lock (GitHub #2564) ------------


def _stub_slug_resolver(
    monkeypatch: pytest.MonkeyPatch, slugs: dict[Path, str | None]
) -> list[Path]:
    """Stub the pre-pass's slug resolver from *slugs*; return the dirs it saw."""
    calls: list[Path] = []

    def _resolve(git_dir: Path) -> str | None:
        calls.append(git_dir)
        return slugs.get(git_dir)

    monkeypatch.setattr(
        "cw.reconcile.review_recipes._shared._resolve_repo_slug", _resolve
    )
    return calls


@pytest.mark.parametrize(
    ("resolved", "expected"),
    [
        ("acme/widgets", None),
        ("ACME/Widgets", None),
        ("other/repo", "other/repo"),
        (None, None),
    ],
    ids=["match", "case_insensitive", "mismatch", "unresolvable_fails_open"],
)
def test_repo_slugs_mismatch_compares_the_captured_slug(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    resolved: str | None,
    expected: str | None,
) -> None:
    calls = _stub_slug_resolver(monkeypatch, {tmp_path: resolved})
    slugs = RepoSlugs()
    slugs.capture(tmp_path)

    assert slugs.mismatch("acme/widgets", tmp_path) == expected
    assert calls == [tmp_path]
    assert tmp_path in slugs


def test_repo_slugs_resolves_a_real_origin(make_git_repo: Any) -> None:
    repo = make_git_repo("slugs-real")
    _set_origin(repo, "https://github.com/other/repo.git")
    slugs = RepoSlugs()
    slugs.capture(repo)

    assert slugs.mismatch("acme/widgets", repo) == "other/repo"


def test_repo_slugs_uncaptured_dir_raises(tmp_path: Path) -> None:
    with pytest.raises(RepoSlugUnavailableError, match="no origin slug"):
        RepoSlugs().mismatch("acme/widgets", tmp_path)


def test_repo_slugs_capture_is_deduplicated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_slug_resolver(monkeypatch, {tmp_path: "acme/widgets"})
    slugs = RepoSlugs()

    slugs.capture(tmp_path)
    slugs.capture(tmp_path)

    assert calls == [tmp_path]
    assert len(slugs) == 1


def test_repo_slugs_spent_budget_skips_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _stub_slug_resolver(monkeypatch, {tmp_path: "acme/widgets"})
    slugs = RepoSlugs(budget_seconds=0)

    slugs.capture(tmp_path)

    assert calls == []
    assert slugs.budget_exhausted is True
    with pytest.raises(RepoSlugUnavailableError):
        slugs.mismatch("acme/widgets", tmp_path)


def test_address_review_without_a_captured_slug_defers_without_burning_the_latch(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A worktree the pre-pass did not capture skips the tick silently: no
    event, no latch stamp, no spawn. The next tick, captured, fires."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _cr_task(worktree_path=make_git_repo("slug-miss-ar"))
    save_dev_queue(DevQueueStore(tasks=[task]))

    with caplog.at_level("INFO", logger="cw.reconcile.review_recipes"):
        jobs = _act_address_review(
            [_candidate_for(task)],
            clients=load_effective_clients(),
            repo_slugs=RepoSlugs(),
        )

    assert jobs == []
    assert stub_spawn.calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    assert load_dev_queue().tasks[0].address_review_fired_at is None
    assert f"review_recipe_repo_slug_unavailable ticket={task.ticket_id}" in (
        caplog.text
    )

    acted = act_then_dispatch(
        _act_address_review,
        _dispatch_address_review_jobs,
        [_candidate_for(task)],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert load_dev_queue().tasks[0].address_review_fired_at is not None


def test_address_review_worktree_moved_since_capture_is_a_miss(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
) -> None:
    """The act phase re-loads the row: a worktree_path other than the one the
    pre-pass captured is a miss and defers, never a stale guard verdict."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    old_wt = make_git_repo("slug-old-wt")
    task = _cr_task(worktree_path=old_wt)
    save_dev_queue(DevQueueStore(tasks=[task]))
    candidates = [_candidate_for(task)]
    clients = load_effective_clients()
    repo_slugs = capture_repo_slugs(candidates, clients=clients)
    moved = task.model_copy(update={"worktree_path": make_git_repo("slug-new-wt")})
    save_dev_queue(DevQueueStore(tasks=[moved]))

    jobs = _act_address_review(candidates, clients=clients, repo_slugs=repo_slugs)

    assert jobs == []
    assert stub_spawn.calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    assert load_dev_queue().tasks[0].address_review_fired_at is None


def test_auto_fix_ci_without_a_captured_slug_defers_without_burning_the_latch(
    tmp_config_dir: Path, make_git_repo: Any
) -> None:
    _acme_workspace_repo(make_git_repo, "https://github.com/acme/widgets.git")
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="ci_failing"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    candidates = [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")]

    jobs = _act_auto_fix_ci(
        candidates, clients=load_effective_clients(), repo_slugs=RepoSlugs()
    )

    assert jobs == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    assert load_dev_queue().tasks[0].auto_fix_ci_fired_at is None

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        candidates,
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert load_dev_queue().tasks[0].auto_fix_ci_fired_at is not None


@pytest.mark.parametrize("case", ["unparseable_pr_url", "unresolvable_client"])
def test_auto_fix_ci_fail_open_branches_need_no_slug(
    tmp_config_dir: Path, make_git_repo: Any, case: str
) -> None:
    """With no guard target there is nothing to look up, so an EMPTY
    ``RepoSlugs`` still fires (the #1198 fail-open is unchanged)."""
    _acme_workspace_repo(make_git_repo, "https://github.com/other/repo.git")
    pr_url = "https://example.com/not-a-pr" if case == "unparseable_pr_url" else _PR_URL
    clients = load_effective_clients() if case == "unparseable_pr_url" else {}
    task = _make_task(pr_url=pr_url, pr_state=_pr_state(attention_state="ci_failing"))
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = act_then_dispatch(
        _act_auto_fix_ci,
        _dispatch_auto_fix_ci_jobs,
        [_candidate(task, RECIPE_AUTO_FIX_CI, "ci_failing")],
        clients=clients,
        repo_slugs=RepoSlugs(),
    )

    assert acted == [task.ticket_id]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def _seed_capture_rows(make_git_repo: Any) -> tuple[Path, Path]:
    """One enabled address_review row and one enabled auto_fix_ci row.

    Returns ``(worktree, workspace)``: the two git dirs the pre-pass probes.
    """
    workspace = make_git_repo("capture-ws")
    write_clients_yaml(ClientSpec("acme", workspace, default_branch="main"))
    worktree = make_git_repo("capture-wt")
    save_dev_queue(
        DevQueueStore(
            tasks=[
                _cr_task(
                    ticket_id="GEN-1",
                    review_recipes={RECIPE_ADDRESS_REVIEW: True},
                    worktree_path=worktree,
                ),
                _cr_task(
                    ticket_id="GEN-2",
                    review_recipes={RECIPE_AUTO_FIX_CI: True},
                    pr_state=_pr_state(state="OPEN", attention_state="ci_failing"),
                ),
            ]
        )
    )
    return worktree, workspace


def test_capture_review_repo_slugs_probes_each_candidate_dir(
    tmp_config_dir: Path, make_git_repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree, workspace = _seed_capture_rows(make_git_repo)
    calls = _stub_slug_resolver(
        monkeypatch, {worktree: "acme/widgets", workspace: "other/repo"}
    )

    slugs = capture_review_repo_slugs(config=_config(), dispatching=True)

    assert calls == [worktree, workspace]
    assert slugs.mismatch("acme/widgets", worktree) is None
    assert slugs.mismatch("acme/widgets", workspace) == "other/repo"


@pytest.mark.parametrize(
    "row",
    [
        "disabled_lane",
        "wrong_attention_state",
        "no_pr_state",
        "no_worktree",
        "missing_worktree",
    ],
)
def test_capture_review_repo_slugs_skips_non_candidates(
    tmp_config_dir: Path,
    tmp_path: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    row: str,
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo("capture-skip")
    enabled = {RECIPE_ADDRESS_REVIEW: True}
    task = {
        "disabled_lane": _cr_task(worktree_path=worktree),
        "wrong_attention_state": _cr_task(
            review_recipes=enabled,
            worktree_path=worktree,
            pr_state=_pr_state(state="OPEN", attention_state="no_reviewer"),
        ),
        "no_pr_state": _cr_task(
            review_recipes=enabled, worktree_path=worktree, pr_state=None
        ),
        "no_worktree": _cr_task(review_recipes=enabled, worktree_path=None),
        "missing_worktree": _cr_task(
            review_recipes=enabled, worktree_path=tmp_path / "gone"
        ),
    }[row]
    save_dev_queue(DevQueueStore(tasks=[task]))
    calls = _stub_slug_resolver(monkeypatch, {})

    capture_review_repo_slugs(config=_config(), dispatching=True)

    assert calls == []


def test_capture_review_repo_slugs_dedups_shared_dirs(
    tmp_config_dir: Path, make_git_repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = make_git_repo("dedup-ws")
    write_clients_yaml(ClientSpec("acme", workspace, default_branch="main"))
    worktree = make_git_repo("dedup-wt")
    ar = {RECIPE_ADDRESS_REVIEW: True}
    ci = {RECIPE_AUTO_FIX_CI: True}
    ci_state = _pr_state(state="OPEN", attention_state="ci_failing")
    save_dev_queue(
        DevQueueStore(
            tasks=[
                _cr_task(ticket_id="GEN-1", review_recipes=ar, worktree_path=worktree),
                _cr_task(ticket_id="GEN-2", review_recipes=ar, worktree_path=worktree),
                _cr_task(ticket_id="GEN-3", review_recipes=ci, pr_state=ci_state),
                _cr_task(ticket_id="GEN-4", review_recipes=ci, pr_state=ci_state),
            ]
        )
    )
    calls = _stub_slug_resolver(monkeypatch, {})

    slugs = capture_review_repo_slugs(config=_config(), dispatching=True)

    assert calls == [worktree, workspace]
    assert len(slugs) == 2


@pytest.mark.parametrize(
    ("config", "dispatching"),
    [(_config(), False), (OrchestratorConfig(), True)],
    ids=["not_dispatching", "recipes_disabled"],
)
def test_capture_review_repo_slugs_is_gated(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    config: OrchestratorConfig,
    *,
    dispatching: bool,
) -> None:
    _seed_capture_rows(make_git_repo)
    calls = _stub_slug_resolver(monkeypatch, {})

    slugs = capture_review_repo_slugs(config=config, dispatching=dispatching)

    assert calls == []
    assert len(slugs) == 0


def test_capture_review_repo_slugs_contains_a_queue_read_error(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``reconcile()`` also serves cw start/cw doctor --reap, so a read
    failure must not fail it: every candidate defers this tick instead."""
    worktree, _workspace = _seed_capture_rows(make_git_repo)

    def _unreadable() -> DevQueueStore:
        msg = "dev queue unreadable"
        raise OSError(msg)

    monkeypatch.setattr("cw.reconcile.review_recipes.core.load_dev_queue", _unreadable)
    calls = _stub_slug_resolver(monkeypatch, {})

    with caplog.at_level("WARNING", logger="cw.reconcile.review_recipes"):
        slugs = capture_review_repo_slugs(config=_config(), dispatching=True)

    assert calls == []
    assert len(slugs) == 0
    assert worktree not in slugs
    assert "review repo-slug pre-pass could not read state" in caplog.text


def test_capture_review_repo_slugs_warns_once_when_the_budget_runs_out(
    tmp_config_dir: Path,
    make_git_repo: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _seed_capture_rows(make_git_repo)
    monkeypatch.setattr(
        "cw.reconcile.review_recipes.core.SLUG_CAPTURE_BUDGET_SECONDS", 0.0
    )
    calls = _stub_slug_resolver(monkeypatch, {})

    with caplog.at_level("WARNING", logger="cw.reconcile.review_recipes"):
        slugs = capture_review_repo_slugs(config=_config(), dispatching=True)

    assert calls == []
    assert len(slugs) == 0
    warnings = [r.getMessage() for r in caplog.records if "budget" in r.getMessage()]
    assert warnings == [
        "reconcile: review repo-slug pre-pass budget (0s) exhausted; captured 0"
        " dir(s), 2 uncaptured; deferring those candidates"
    ]


def test_dispatching_acts_run_no_git_once_slugs_are_captured(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run_review_recipes`` (which runs under sessions_lock) reads the slugs
    and never runs git; with nothing captured it defers, still with no git."""
    _seed_capture_rows(make_git_repo)
    captured = capture_review_repo_slugs(config=_config(), dispatching=True)

    def _no_git(*_args: object, **_kwargs: object) -> None:
        pytest.fail("the review-recipe act phases must not run git")

    monkeypatch.setattr("cw.pr_hydrate.run_git", _no_git)
    monkeypatch.setattr("cw.pr_hydrate._resolve_repo_slug", _no_git)
    monkeypatch.setattr(
        "cw.reconcile.review_recipes._shared._resolve_repo_slug", _no_git
    )

    uncaptured = DeferredReviewDispatch()
    run_review_recipes(config=_config(), jobs=DeferredReconcileJobs(review=uncaptured))
    assert uncaptured == DeferredReviewDispatch()
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []

    sink = DeferredReviewDispatch()
    run_review_recipes(
        config=_config(),
        jobs=DeferredReconcileJobs(review=sink),
        repo_slugs=captured,
    )
    assert [j.ticket_id for j in sink.address_review] == ["GEN-1"]
    assert [j.ticket_id for j in sink.auto_fix_ci] == ["GEN-2"]


# --- request_reviewer ------------------------------------------------------


def test_detect_request_reviewer_fires_on_no_reviewer() -> None:
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    cands = _detect_request_reviewer(
        [task],
        clients=enabling_clients_for(RECIPE_REQUEST_REVIEWER),
        config=_config(),
    )
    assert len(cands) == 1
    assert cands[0].recipe == RECIPE_REQUEST_REVIEWER
    assert cands[0].attention_state == "no_reviewer"


def _stub_strategy(monkeypatch: pytest.MonkeyPatch, strategy: ReviewStrategy) -> None:
    monkeypatch.setattr(
        "cw.reconcile.review_recipes.request_reviewer.resolve_review_strategy",
        lambda _root: strategy,
    )


def test_act_request_reviewer_ci_mode_silent_skip(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("ci", None))
    calls: list[Any] = []
    monkeypatch.setattr("cw.gh.add_pr_reviewer", lambda *a, **kw: calls.append((a, kw)))

    acted = act_then_dispatch(
        _act_request_reviewer,
        _dispatch_reviewer_jobs,
        [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )

    assert acted == []
    assert calls == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


@pytest.mark.parametrize(
    ("mode", "handle"),
    [("repo_owner", "alice"), ("reviewer_team", "acme/reviewers")],
)
def test_act_request_reviewer_configured_mode_calls_gh_helper(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    handle: str,
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy(mode, handle))  # type: ignore[arg-type]
    calls: list[tuple[str, str]] = []
    store_before = load_dev_queue()

    def _fake_add(
        pr_ref: str, reviewer: str, **_kw: Any
    ) -> subprocess.CompletedProcess[bytes]:
        # emit-before-action: PR_ACTION_TAKEN is durable before the gh call.
        taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        assert any(e.correlation_id == task.ticket_id for e in taken)
        calls.append((pr_ref, reviewer))
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr("cw.gh.add_pr_reviewer", _fake_add)

    acted = act_then_dispatch(
        _act_request_reviewer,
        _dispatch_reviewer_jobs,
        [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    assert calls == [(_PR_URL, handle)]
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    payload = taken[-1].payload
    assert payload["review_strategy_mode"] == mode
    assert payload["reviewer_handle"] == handle
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []
    # request_reviewer's only dev-queue mutation is the one-shot
    # request_reviewer_fired_at latch (GitHub #1197); everything else on the
    # row must stay byte-for-byte unchanged.
    after_task = load_dev_queue().tasks[0]
    assert after_task.request_reviewer_fired_at is not None
    assert (
        after_task.model_copy(update={"request_reviewer_fired_at": None})
        == store_before.tasks[0]
    )


def test_act_request_reviewer_scopes_gh_call_to_client_cwd(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1279: the deferred add_pr_reviewer gh call is cwd-scoped to the
    client's repo (via _ReviewerJob.cwd), not the ambient CWD."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))
    cwds: list[object] = []

    def _fake_add(
        _pr_ref: str, _reviewer: str, **kw: Any
    ) -> subprocess.CompletedProcess[bytes]:
        cwds.append(kw.get("cwd"))
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr("cw.gh.add_pr_reviewer", _fake_add)

    acted = act_then_dispatch(
        _act_request_reviewer,
        _dispatch_reviewer_jobs,
        [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )

    assert acted == [task.ticket_id]
    # _git_dir(acme) == workspace_path == tmp_config_dir (no repo_path set).
    assert cwds == [tmp_config_dir]


def test_act_request_reviewer_gh_call_fails_emits_failed(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))
    monkeypatch.setattr(
        "cw.gh.add_pr_reviewer",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            args=[], returncode=1, stderr=b"permission denied"
        ),
    )

    acted = act_then_dispatch(
        _act_request_reviewer,
        _dispatch_reviewer_jobs,
        [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )

    assert acted == []
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert len(taken) == 1  # optimistic PR_ACTION_TAKEN still recorded pre-call
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id
    assert "permission denied" in failed[0].payload["error"]


def test_act_request_reviewer_gh_call_errors_emits_failed(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``add_pr_reviewer`` returns None on a subprocess error/timeout — a
    distinct failure shape from a non-zero returncode, exercised separately."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))
    monkeypatch.setattr("cw.gh.add_pr_reviewer", lambda *_a, **_kw: None)

    acted = act_then_dispatch(
        _act_request_reviewer,
        _dispatch_reviewer_jobs,
        [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )

    assert acted == []
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert len(taken) == 1  # optimistic PR_ACTION_TAKEN still recorded pre-call
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id
    assert "gh call failed" in failed[0].payload["error"]


def test_act_request_reviewer_misconfigured_mode_missing_handle_emits_failed(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", None))
    monkeypatch.setattr(
        "cw.gh.add_pr_reviewer",
        lambda *_a, **_kw: pytest.fail(
            "gh must not be called for a misconfigured mode"
        ),
    )

    with caplog.at_level("WARNING"):
        acted = act_then_dispatch(
            _act_request_reviewer,
            _dispatch_reviewer_jobs,
            [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
            clients=load_effective_clients(),
        )

    assert acted == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].correlation_id == task.ticket_id


def test_request_reviewer_fires_once_per_episode(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))
    monkeypatch.setattr(
        "cw.gh.add_pr_reviewer",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0),
    )
    clients = load_effective_clients()
    candidate = _candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")

    acted1 = act_then_dispatch(
        _act_request_reviewer, _dispatch_reviewer_jobs, [candidate], clients=clients
    )
    assert acted1 == [task.ticket_id]
    assert load_dev_queue().tasks[0].request_reviewer_fired_at is not None

    # Hold the hydrated row at reviewer_count == 0 across N further ticks
    # (simulating hydration lag, per the ticket's acceptance criterion): detect
    # still yields a candidate every tick, but the latch blocks a re-fire.
    for _ in range(5):
        acted_n = act_then_dispatch(
            _act_request_reviewer, _dispatch_reviewer_jobs, [candidate], clients=clients
        )
        assert acted_n == []
    taken = [
        e
        for e in read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        if e.correlation_id == task.ticket_id
    ]
    assert len(taken) == 1


def test_request_reviewer_latch_clears_on_episode_end(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(pr_url=_PR_URL, pr_state=_pr_state(attention_state="no_reviewer"))
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))
    monkeypatch.setattr(
        "cw.gh.add_pr_reviewer",
        lambda *_a, **_kw: subprocess.CompletedProcess(args=[], returncode=0),
    )
    clients = load_effective_clients()
    candidate = _candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")

    assert act_then_dispatch(
        _act_request_reviewer, _dispatch_reviewer_jobs, [candidate], clients=clients
    ) == [task.ticket_id]

    # Episode ends: hydration moves the PR off no_reviewer.
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="ready_to_approve")
    save_dev_queue(store)

    # Clear pass runs even with zero candidates.
    assert (
        act_then_dispatch(
            _act_request_reviewer, _dispatch_reviewer_jobs, [], clients=clients
        )
        == []
    )
    assert load_dev_queue().tasks[0].request_reviewer_fired_at is None

    # Genuine re-entry into no_reviewer fires again (episode semantics).
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="no_reviewer")
    save_dev_queue(store)
    assert act_then_dispatch(
        _act_request_reviewer, _dispatch_reviewer_jobs, [candidate], clients=clients
    ) == [task.ticket_id]


def _no_reviewer_task(**kwargs: Any) -> TicketTask:
    """A no_reviewer row that opts the request_reviewer recipe in."""
    return _make_task(
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="no_reviewer"),
        review_recipes={RECIPE_REQUEST_REVIEWER: True},
        **kwargs,
    )


def test_act_request_reviewer_returns_jobs_and_makes_no_gh_call(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1232: the act phase stamps the latch and emits PR_ACTION_TAKEN under
    dev_queue_lock, then hands the gh call back as a ``_ReviewerJob`` (with the
    client it is scoped to) instead of calling gh itself."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _no_reviewer_task()
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))
    monkeypatch.setattr(
        "cw.gh.add_pr_reviewer",
        lambda *_a, **_kw: pytest.fail("the act phase must not call gh"),
    )

    jobs = _act_request_reviewer(
        [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )

    assert [(j.client, j.ticket_id, j.pr_url, j.handle) for j in jobs] == [
        ("acme", task.ticket_id, _PR_URL, "alice")
    ]
    assert jobs[0].cwd == tmp_config_dir
    assert load_dev_queue().tasks[0].request_reviewer_fired_at is not None
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert [e.correlation_id for e in taken] == [task.ticket_id]


def test_run_review_recipes_queues_the_reviewer_request_before_the_next_recipe(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1232: run_review_recipes appends the reviewer request to the post-lock
    sink, labelled per client and ticket, the moment its act returns -- before
    escalate_merge_block runs -- and gh is called only when the sink drains."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _no_reviewer_task()
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))
    gh_calls: list[tuple[str, str]] = []

    def _fake_add(
        pr_ref: str, reviewer: str, **_kw: Any
    ) -> subprocess.CompletedProcess[bytes]:
        gh_calls.append((pr_ref, reviewer))
        return subprocess.CompletedProcess(args=[], returncode=0)

    monkeypatch.setattr("cw.gh.add_pr_reviewer", _fake_add)
    jobs = DeferredReconcileJobs()
    queued_at_next_recipe: list[list[str]] = []

    def _escalate_spy(*_args: object, **_kwargs: object) -> list[str]:
        queued_at_next_recipe.append([job.label for job in jobs.post_lock])
        return []

    monkeypatch.setattr(
        "cw.reconcile.review_recipes.core._act_escalate_merge_block", _escalate_spy
    )

    acted = run_review_recipes(config=_config(), jobs=jobs)

    assert acted == []
    assert queued_at_next_recipe == [[f"reviewer_request:acme:{task.ticket_id}"]]
    assert gh_calls == []

    run_post_lock_jobs(jobs)

    assert gh_calls == [(_PR_URL, "alice")]
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def test_reviewer_request_job_crash_is_recorded_through_run_isolated(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reviewer-request job whose gh call raises is isolated by
    ``_run_isolated``: logged and corrected with PR_ACTION_FAILED, so the
    post-lock drain never sees it fail."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _no_reviewer_task()
    save_dev_queue(DevQueueStore(tasks=[task]))
    _stub_strategy(monkeypatch, ReviewStrategy("repo_owner", "alice"))

    def _boom(*_args: object, **_kwargs: object) -> None:
        msg = "gh binary vanished"
        raise OSError(msg)

    monkeypatch.setattr("cw.gh.add_pr_reviewer", _boom)
    jobs = DeferredReconcileJobs()
    run_review_recipes(config=_config(), jobs=jobs)

    with caplog.at_level("ERROR"):
        run_post_lock_jobs(jobs)

    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert [e.correlation_id for e in failed] == [task.ticket_id]
    assert "OSError: gh binary vanished" in failed[0].payload["error"]
    assert f"review_recipe_dispatch_crashed ticket={task.ticket_id}" in caplog.text
    assert "post_lock_job_failed" not in caplog.text


# --- escalate_merge_block --------------------------------------------------


def test_detect_escalate_merge_block_fires_on_merge_blocked() -> None:
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state="merge_blocked")
    )
    cands = _detect_escalate_merge_block(
        [task],
        clients=enabling_clients_for(RECIPE_ESCALATE_MERGE_BLOCK),
        config=_config(),
    )
    assert len(cands) == 1
    assert cands[0].recipe == RECIPE_ESCALATE_MERGE_BLOCK
    assert cands[0].attention_state == "merge_blocked"


def _detect_escalate(clients: dict[str, ClientConfig]) -> list[ReviewRecipeCandidate]:
    return _detect_escalate_merge_block(
        load_dev_queue().tasks, clients=clients, config=_config()
    )


def test_escalate_merge_block_fires_once_per_episode(tmp_config_dir: Path) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state="merge_blocked")
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    clients = enabling_clients_for(RECIPE_ESCALATE_MERGE_BLOCK)

    acted1 = _act_escalate_merge_block(_detect_escalate(clients))
    assert acted1 == [task.ticket_id]
    assert load_dev_queue().tasks[0].escalate_merge_block_fired_at is not None

    # Second tick, state unchanged: detect still yields a candidate, but the
    # latch blocks a re-fire.
    acted2 = _act_escalate_merge_block(_detect_escalate(clients))
    assert acted2 == []
    taken = [
        e
        for e in read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        if e.correlation_id == task.ticket_id
    ]
    assert len(taken) == 1


def test_escalate_merge_block_latch_clears_on_episode_end(
    tmp_config_dir: Path,
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state="merge_blocked")
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    clients = enabling_clients_for(RECIPE_ESCALATE_MERGE_BLOCK)

    assert _act_escalate_merge_block(_detect_escalate(clients)) == [task.ticket_id]

    # Episode ends: hydration moves the PR off merge_blocked.
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="ready_to_approve")
    save_dev_queue(store)

    cands = _detect_escalate(clients)
    assert cands == []
    _act_escalate_merge_block(cands)  # clear pass runs even with no candidates
    assert load_dev_queue().tasks[0].escalate_merge_block_fired_at is None

    # Genuine re-entry into merge_blocked fires again (episode semantics).
    store = load_dev_queue()
    store.tasks[0].pr_state = _pr_state(attention_state="merge_blocked")
    save_dev_queue(store)
    assert _act_escalate_merge_block(_detect_escalate(clients)) == [task.ticket_id]


# --- routing ---------------------------------------------------------------

# Every detect wrapper, keyed by recipe. The CHANGELOG repair detector also
# matches merge_blocked, but only for a CONFLICTING/DIRTY COMPLETED row; the
# default _pr_state (MERGEABLE/CLEAN) keeps the routing below exactly-one.
_ROUTED_DETECTS: dict[str, Callable[..., list[ReviewRecipeCandidate]]] = {
    RECIPE_ADDRESS_REVIEW: _detect_address_review,
    RECIPE_AUTO_FIX_CI: _detect_auto_fix_ci,
    RECIPE_REQUEST_REVIEWER: _detect_request_reviewer,
    RECIPE_ESCALATE_MERGE_BLOCK: _detect_escalate_merge_block,
    RECIPE_REPAIR_CHANGELOG_CONFLICT: _detect_repair_changelog_conflict,
    RECIPE_REPAIR_MECHANICAL_CONFLICT: _detect_repair_mechanical_conflict,
}


def _mechanical_client(*lanes: LaneConfig) -> ClientConfig:
    """``acme`` with lanes and a ``mechanical_conflict_repair`` entry (#2917)."""
    return _client_with_lanes(*lanes).model_copy(
        update={
            "mechanical_conflict_repair": MechanicalConflictRepairConfig(
                paths=["migrations/**"],
                repair_command=["scripts/rechain.sh"],
                verify_command=["scripts/check.sh"],
            )
        }
    )


@pytest.mark.parametrize(
    ("attention_state", "expected_recipe"),
    [
        ("changes_requested", RECIPE_ADDRESS_REVIEW),
        ("ci_failing", RECIPE_AUTO_FIX_CI),
        ("no_reviewer", RECIPE_REQUEST_REVIEWER),
        ("merge_blocked", RECIPE_ESCALATE_MERGE_BLOCK),
        ("ready_to_approve", None),
    ],
)
def test_attention_state_routes_to_exactly_one_recipe(
    attention_state: str, expected_recipe: str | None
) -> None:
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state=attention_state)
    )
    clients = enabling_clients_for(*_ROUTED_DETECTS)
    cfg = _config()
    firing = {
        recipe
        for recipe, fn in _ROUTED_DETECTS.items()
        if fn([task], clients=clients, config=cfg)
    }
    assert firing == (set() if expected_recipe is None else {expected_recipe})


def test_conflicting_dirty_completed_row_is_the_documented_overlap() -> None:
    """#2771: a CONFLICTING/DIRTY COMPLETED merge_blocked row is a candidate for
    both escalate_merge_block (the page) and repair_changelog_conflict."""
    task = _make_task(
        status=QueueItemStatus.COMPLETED,
        pr_url=_PR_URL,
        pr_state=_pr_state(
            attention_state="merge_blocked",
            mergeable="CONFLICTING",
            merge_state_status="DIRTY",
        ),
    )
    clients = enabling_clients_for(*_ROUTED_DETECTS)
    cfg = _config()

    firing = {
        recipe
        for recipe, fn in _ROUTED_DETECTS.items()
        if fn([task], clients=clients, config=cfg)
    }

    assert firing == {RECIPE_ESCALATE_MERGE_BLOCK, RECIPE_REPAIR_CHANGELOG_CONFLICT}


def test_entry_adds_third_candidate_to_the_overlap() -> None:
    """#2917: with a mechanical_conflict_repair entry, the same row is also a
    repair_mechanical_conflict candidate (a three-way documented overlap)."""
    task = _make_task(
        status=QueueItemStatus.COMPLETED,
        pr_url=_PR_URL,
        pr_state=_pr_state(
            attention_state="merge_blocked",
            mergeable="CONFLICTING",
            merge_state_status="DIRTY",
        ),
    )
    lane = LaneConfig(
        name="default", review_recipes=dict.fromkeys(_ROUTED_DETECTS, True)
    )
    clients = {"acme": _mechanical_client(lane)}
    cfg = _config()

    firing = {
        recipe
        for recipe, fn in _ROUTED_DETECTS.items()
        if fn([task], clients=clients, config=cfg)
    }

    assert firing == {
        RECIPE_ESCALATE_MERGE_BLOCK,
        RECIPE_REPAIR_CHANGELOG_CONFLICT,
        RECIPE_REPAIR_MECHANICAL_CONFLICT,
    }


def test_ready_to_approve_adds_no_action() -> None:
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state="ready_to_approve")
    )
    clients = enabling_clients_for(
        RECIPE_ADDRESS_REVIEW,
        RECIPE_AUTO_FIX_CI,
        RECIPE_REQUEST_REVIEWER,
        RECIPE_ESCALATE_MERGE_BLOCK,
    )
    cfg = _config()
    for fn in (
        _detect_address_review,
        _detect_auto_fix_ci,
        _detect_request_reviewer,
        _detect_escalate_merge_block,
    ):
        assert fn([task], clients=clients, config=cfg) == []


def test_run_review_recipes_wires_escalate_merge_block(tmp_config_dir: Path) -> None:
    """run_review_recipes drives the new escalate_merge_block recipe end-to-end."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    # Opt the ticket into escalate_merge_block via the highest tier.
    task = _make_task(
        pr_url=_PR_URL,
        pr_state=_pr_state(attention_state="merge_blocked"),
        review_recipes={RECIPE_ESCALATE_MERGE_BLOCK: True},
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    acted = _run_review_recipes_and_dispatch(config=_config())

    assert task.ticket_id in acted
    assert load_dev_queue().tasks[0].escalate_merge_block_fired_at is not None
    taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
    assert any(e.correlation_id == task.ticket_id for e in taken)


# --- anomaly / stale / vanished branches -----------------------------------


def _orphan_candidate(recipe: str, attention_state: str) -> ReviewRecipeCandidate:
    """A candidate whose (ticket_id, client) row is absent from the store."""
    return ReviewRecipeCandidate(
        ticket_id="GONE",
        client="acme",
        lane="default",
        recipe=recipe,
        attention_state=attention_state,
        pr_url=_PR_URL,
        evidence={},
        session_id=None,
    )


def test_act_auto_fix_ci_vanished_row_silent_skip(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    save_dev_queue(DevQueueStore(tasks=[]))  # row deleted between detect and act
    monkeypatch.setattr(
        "cw.dev_queue.add_ticket", lambda _t: pytest.fail("no dispatch for a gone row")
    )
    assert (
        act_then_dispatch(
            _act_auto_fix_ci,
            _dispatch_auto_fix_ci_jobs,
            [_orphan_candidate(RECIPE_AUTO_FIX_CI, "ci_failing")],
            clients={},
        )
        == []
    )
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []


def test_act_request_reviewer_vanished_row_silent_skip(tmp_config_dir: Path) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    save_dev_queue(DevQueueStore(tasks=[]))
    acted = act_then_dispatch(
        _act_request_reviewer,
        _dispatch_reviewer_jobs,
        [_orphan_candidate(RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )
    assert acted == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []


def test_act_request_reviewer_stale_row_silent_skip(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state="ready_to_approve")
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    monkeypatch.setattr(
        "cw.gh.add_pr_reviewer", lambda *_a, **_kw: pytest.fail("no gh for a stale row")
    )
    acted = act_then_dispatch(
        _act_request_reviewer,
        _dispatch_reviewer_jobs,
        [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
        clients=load_effective_clients(),
    )
    assert acted == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED]) == []


def test_act_request_reviewer_missing_client_emits_failed(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    write_clients_yaml(
        ClientSpec("acme", tmp_config_dir, default_branch="main")
    )  # defines acme, not ghost
    task = _make_task(
        client="ghost",
        pr_url="https://github.com/ghost/widgets/pull/42",
        pr_state=_pr_state(attention_state="no_reviewer"),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    monkeypatch.setattr(
        "cw.gh.add_pr_reviewer",
        lambda *_a, **_kw: pytest.fail("no gh for an unresolvable client"),
    )
    with caplog.at_level("WARNING"):
        acted = act_then_dispatch(
            _act_request_reviewer,
            _dispatch_reviewer_jobs,
            [_candidate(task, RECIPE_REQUEST_REVIEWER, "no_reviewer")],
            clients=load_effective_clients(),
        )
    assert acted == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    failed = read_events(event_types=[OrchestratorEventType.PR_ACTION_FAILED])
    assert len(failed) == 1
    assert failed[0].payload["client"] == "ghost"


def test_act_escalate_merge_block_vanished_row_silent_skip(
    tmp_config_dir: Path,
) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    save_dev_queue(DevQueueStore(tasks=[]))
    acted = _act_escalate_merge_block(
        [_orphan_candidate(RECIPE_ESCALATE_MERGE_BLOCK, "merge_blocked")]
    )
    assert acted == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []


def test_act_escalate_merge_block_stale_row_silent_skip(tmp_config_dir: Path) -> None:
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    # Re-loaded row moved off merge_blocked -> _fire returns False, no event.
    task = _make_task(
        pr_url=_PR_URL, pr_state=_pr_state(attention_state="ready_to_approve")
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    acted = _act_escalate_merge_block(
        [_candidate(task, RECIPE_ESCALATE_MERGE_BLOCK, "merge_blocked")]
    )
    assert acted == []
    assert read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN]) == []
    assert load_dev_queue().tasks[0].escalate_merge_block_fired_at is None


# --- outbound consent gate (RFC 0011 B2, #1159) -----------------------------


class TestResolveOutboundConsentAllowed:
    """Two-party consent gate for outbound acting toward another's PR.

    Party 1 (operator): ``config.review_recipes_enabled``, the existing
    review-recipes master switch (RFC 0010 P3). Party 2 (target): an active
    ``WatchedPr`` for the queried ``pr_url`` (RFC 0011 S2). See R1-R4.
    """

    _PR_URL = "https://github.com/acme/widgets/pull/42"

    def test_switch_off_returns_false_regardless_of_watched_pr(self) -> None:
        """The master switch off gates outbound action shut, even with an
        active WatchedPr match present."""
        assert (
            resolve_outbound_consent_allowed(
                self._PR_URL,
                config=_config(review_recipes_enabled=False),
                watched_prs=[_watched(pr_number=42)],
            )
            is False
        )

    def test_switch_on_active_match_returns_true(self) -> None:
        """Switch on + an active WatchedPr for this pr_url -> True."""
        assert (
            resolve_outbound_consent_allowed(
                self._PR_URL,
                config=_config(),
                watched_prs=[_watched(pr_number=42)],
            )
            is True
        )

    def test_switch_on_no_match_returns_false(self) -> None:
        """Switch on but no WatchedPr for this pr_url -> False."""
        assert (
            resolve_outbound_consent_allowed(
                self._PR_URL,
                config=_config(),
                watched_prs=[_watched(pr_number=99)],
            )
            is False
        )
        assert (
            resolve_outbound_consent_allowed(
                self._PR_URL,
                config=_config(),
                watched_prs=[],
            )
            is False
        )

    def test_switch_on_dismissed_watched_pr_returns_false(self) -> None:
        """A dismissed WatchedPr matching this pr_url does not open the
        channel -- only an active one does."""
        assert (
            resolve_outbound_consent_allowed(
                self._PR_URL,
                config=_config(),
                watched_prs=[_watched(pr_number=42, status="dismissed")],
            )
            is False
        )


# ---------------------------------------------------------------------------
# #1201 — repeat-fire burst detector + fired-at getters (anomaly layer)
# ---------------------------------------------------------------------------


def _record_taken(ticket_id: str, recipe: str, *, client: str = "acme") -> None:
    """Seed one PR_ACTION_TAKEN event for (ticket_id, recipe) at the frozen now."""
    record_event(
        OrchestratorEventType.PR_ACTION_TAKEN,
        {
            "ticket_id": ticket_id,
            "recipe": recipe,
            "client": client,
        },
        correlation_id=ticket_id,
    )


def _repeat_fire_payload_base(
    ticket_id: str = "GEN-1",
    recipe: str = RECIPE_ADDRESS_REVIEW,
    *,
    client: str = "acme",
) -> dict[str, object]:
    return {
        "client": client,
        "lane": "default",
        "recipe": recipe,
        "ticket_id": ticket_id,
        "pr_url": "https://github.com/acme/widgets/pull/42",
        "attention_state": "changes_requested",
        "session_id": "sess-1",
        "evidence_snapshot": {},
    }


class TestDetectRepeatFireCounts:
    """_detect_repeat_fire_counts: stateless per-(client, ticket, recipe) count."""

    def test_empty_inbox_returns_empty_dict(self, tmp_config_dir: Path) -> None:
        assert _detect_repeat_fire_counts(config=_config()) == {}

    def test_counts_within_window_grouped_by_client_ticket_and_recipe(
        self, tmp_config_dir: Path
    ) -> None:
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        with freeze_time(base):
            _record_taken("GEN-1", RECIPE_ADDRESS_REVIEW)
            _record_taken("GEN-1", RECIPE_ADDRESS_REVIEW)
            _record_taken("GEN-1", RECIPE_AUTO_FIX_CI)
            _record_taken("GEN-2", RECIPE_ADDRESS_REVIEW)
        counts = _detect_repeat_fire_counts(
            config=_config(), now=base + timedelta(minutes=1)
        )
        assert counts[("acme", "GEN-1", RECIPE_ADDRESS_REVIEW)] == 2
        assert counts[("acme", "GEN-1", RECIPE_AUTO_FIX_CI)] == 1
        assert counts[("acme", "GEN-2", RECIPE_ADDRESS_REVIEW)] == 1

    def test_events_outside_window_excluded(self, tmp_config_dir: Path) -> None:
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        with freeze_time(base - timedelta(minutes=30)):
            _record_taken("GEN-1", RECIPE_ADDRESS_REVIEW)  # 30 min ago — excluded
        with freeze_time(base):
            _record_taken("GEN-1", RECIPE_ADDRESS_REVIEW)  # inside — counted
        counts = _detect_repeat_fire_counts(
            config=_config(), now=base + timedelta(minutes=1)
        )
        assert counts[("acme", "GEN-1", RECIPE_ADDRESS_REVIEW)] == 1

    def test_event_exactly_at_cutoff_included(self, tmp_config_dir: Path) -> None:
        """The cutoff boundary is inclusive: an event at exactly now-window counts."""
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        window = _config().review_recipe_repeat_fire_window_minutes
        with freeze_time(base - timedelta(minutes=window)):
            _record_taken("GEN-1", RECIPE_ADDRESS_REVIEW)  # exactly at cutoff
        counts = _detect_repeat_fire_counts(config=_config(), now=base)
        assert counts[("acme", "GEN-1", RECIPE_ADDRESS_REVIEW)] == 1

    def test_read_events_failure_returns_empty_dict(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom(**_kwargs: Any) -> list[Any]:
            msg = "inbox unreadable"
            raise OSError(msg)

        monkeypatch.setattr("cw.reconcile.review_recipes.core.read_events", _boom)
        assert _detect_repeat_fire_counts(config=_config()) == {}

    def test_malformed_payload_missing_keys_skipped(self, tmp_config_dir: Path) -> None:
        """A PR_ACTION_TAKEN with no/non-str client+ticket_id+recipe is not counted."""
        record_event(
            OrchestratorEventType.PR_ACTION_TAKEN,
            {"client": "acme"},  # no ticket_id / recipe
        )
        record_event(
            OrchestratorEventType.PR_ACTION_TAKEN,
            {"client": "acme", "ticket_id": 123, "recipe": None},  # non-str values
        )
        record_event(
            OrchestratorEventType.PR_ACTION_TAKEN,
            {"ticket_id": "GEN-1", "recipe": RECIPE_ADDRESS_REVIEW},  # no client
        )
        assert _detect_repeat_fire_counts(config=_config()) == {}

    def test_isolates_by_client_same_ticket_id(self, tmp_config_dir: Path) -> None:
        """Two clients whose numeric ticket_id collides don't share a count."""
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        with freeze_time(base):
            for _ in range(4):
                _record_taken("42", RECIPE_ADDRESS_REVIEW, client="acme")
            _record_taken("42", RECIPE_ADDRESS_REVIEW, client="widgetco")
        counts = _detect_repeat_fire_counts(
            config=_config(), now=base + timedelta(minutes=1)
        )
        assert counts[("acme", "42", RECIPE_ADDRESS_REVIEW)] == 4
        assert counts[("widgetco", "42", RECIPE_ADDRESS_REVIEW)] == 1


class TestRecordPrActionTaken:
    """_record_pr_action_taken: always records, escalates on exact crossing."""

    def test_records_event_regardless_of_count(self, tmp_config_dir: Path) -> None:
        _record_pr_action_taken(
            _repeat_fire_payload_base(),
            "acme",
            "GEN-1",
            RECIPE_ADDRESS_REVIEW,
            config=_config(),
            repeat_fire_counts={},
            lane="default",
        )
        taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        assert len(taken) == 1
        assert taken[0].correlation_id == "GEN-1"

    def test_exact_crossing_emits_session_needs_attention(
        self, tmp_config_dir: Path
    ) -> None:
        cfg = _config(
            review_recipe_repeat_fire_threshold=5,
            review_recipe_repeat_fire_window_minutes=20,
        )
        counts = {("acme", "GEN-1", RECIPE_ADDRESS_REVIEW): 4}  # prior 4 + this = 5
        _record_pr_action_taken(
            _repeat_fire_payload_base(),
            "acme",
            "GEN-1",
            RECIPE_ADDRESS_REVIEW,
            config=cfg,
            repeat_fire_counts=counts,
            lane="default",
        )
        attn = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
        assert len(attn) == 1
        assert attn[0].payload["paused_status"] == _REPEAT_FIRE_REASON
        assert attn[0].payload["ticket_id"] == "GEN-1"
        assert attn[0].payload["recipe"] == RECIPE_ADDRESS_REVIEW
        assert attn[0].payload["client"] == "acme"
        assert attn[0].payload["repeat_fire_count"] == 5
        assert attn[0].payload["window_minutes"] == 20
        assert attn[0].payload["lane"] == "default"

    def test_below_threshold_no_attention_event(self, tmp_config_dir: Path) -> None:
        cfg = _config(review_recipe_repeat_fire_threshold=5)
        counts = {("acme", "GEN-1", RECIPE_ADDRESS_REVIEW): 2}  # prior 2 + this = 3
        _record_pr_action_taken(
            _repeat_fire_payload_base(),
            "acme",
            "GEN-1",
            RECIPE_ADDRESS_REVIEW,
            config=cfg,
            repeat_fire_counts=counts,
            lane="default",
        )
        assert (
            read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
            == []
        )

    def test_past_threshold_no_re_fire(self, tmp_config_dir: Path) -> None:
        cfg = _config(review_recipe_repeat_fire_threshold=5)
        counts = {("acme", "GEN-1", RECIPE_ADDRESS_REVIEW): 5}  # prior 5 + this = 6 > 5
        _record_pr_action_taken(
            _repeat_fire_payload_base(),
            "acme",
            "GEN-1",
            RECIPE_ADDRESS_REVIEW,
            config=cfg,
            repeat_fire_counts=counts,
            lane="default",
        )
        assert (
            read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
            == []
        )

    def test_missing_key_defaults_to_zero(self, tmp_config_dir: Path) -> None:
        cfg = _config(review_recipe_repeat_fire_threshold=1)  # 0 + this = 1 == 1
        _record_pr_action_taken(
            _repeat_fire_payload_base(),
            "acme",
            "GEN-1",
            RECIPE_ADDRESS_REVIEW,
            config=cfg,
            repeat_fire_counts={},
            lane="default",
        )
        attn = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
        assert len(attn) == 1

    def test_none_config_records_without_burst_check(
        self, tmp_config_dir: Path
    ) -> None:
        """A direct _act_* call (no burst wiring) still records PR_ACTION_TAKEN."""
        _record_pr_action_taken(
            _repeat_fire_payload_base(),
            "acme",
            "GEN-1",
            RECIPE_ADDRESS_REVIEW,
            config=None,
            repeat_fire_counts=None,
            lane="default",
        )
        assert (
            len(read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])) == 1
        )
        assert (
            read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
            == []
        )

    def test_different_client_same_ticket_id_isolated_count(
        self, tmp_config_dir: Path
    ) -> None:
        """Tenant A's fire count is unaffected by tenant B's fires on the same id.

        Guards two distinct regression classes: (a) ``client`` dropped from the
        key entirely — a legacy ``(ticket_id, recipe)`` 2-tuple lookup would hit
        tenant B's count — and (b) ``client`` swapped/hardcoded to another
        tenant's value. A dict-typed regression on (a) is caught at the *type*
        level by mypy --strict on ``src/`` (the parameter is
        ``dict[tuple[str, str, str], int]``); this test additionally proves the
        *runtime* isolation a type annotation alone can't verify.
        """
        cfg = _config(review_recipe_repeat_fire_threshold=5)
        counts: dict[tuple[str, ...], int] = {
            ("42", RECIPE_ADDRESS_REVIEW): 4,  # legacy 2-tuple shape (regression a)
            ("widgetco", "42", RECIPE_ADDRESS_REVIEW): 4,  # tenant B, 1 short
        }
        _record_pr_action_taken(
            _repeat_fire_payload_base("42", RECIPE_ADDRESS_REVIEW, client="acme"),
            "acme",
            "42",
            RECIPE_ADDRESS_REVIEW,
            config=cfg,
            repeat_fire_counts=counts,
            lane="default",
        )
        # Tenant A's own count (absent from the ("acme", "42", recipe) key)
        # starts at 0 + this = 1, nowhere near the threshold — neither the
        # legacy 2-tuple shape nor tenant B's 3-tuple entry must leak in.
        assert (
            read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
            == []
        )

    def test_lane_present_in_attention_payload(self, tmp_config_dir: Path) -> None:
        """The new ``lane`` kwarg (#1333) lands in the SESSION_NEEDS_ATTENTION
        payload distinctly from ``_repeat_fire_payload_base``'s own pre-existing
        ``"lane": "default"`` key, which feeds the unrelated PR_ACTION_TAKEN
        payload only (via ``_review_payload_base``) and is never read here."""
        cfg = _config(
            review_recipe_repeat_fire_threshold=5,
            review_recipe_repeat_fire_window_minutes=20,
        )
        counts = {("acme", "GEN-1", RECIPE_ADDRESS_REVIEW): 4}  # prior 4 + this = 5
        _record_pr_action_taken(
            _repeat_fire_payload_base(),
            "acme",
            "GEN-1",
            RECIPE_ADDRESS_REVIEW,
            config=cfg,
            repeat_fire_counts=counts,
            lane="bugs",
        )
        attn = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
        assert len(attn) == 1
        assert attn[0].payload["lane"] == "bugs"


class TestRecipeFiredAtGetters:
    """RECIPE_FIRED_AT_GETTERS reads the correct per-recipe latch field."""

    def test_getters_cover_all_four_recipes(self) -> None:
        assert set(RECIPE_FIRED_AT_GETTERS) == {
            RECIPE_ADDRESS_REVIEW,
            RECIPE_AUTO_FIX_CI,
            RECIPE_REQUEST_REVIEWER,
            RECIPE_ESCALATE_MERGE_BLOCK,
        }
        # 1:1 with the attention-state routing map.
        assert set(RECIPE_FIRED_AT_GETTERS) == set(RECIPE_ATTENTION_STATES)

    @pytest.mark.parametrize(
        ("recipe", "field"),
        [
            (RECIPE_ADDRESS_REVIEW, "address_review_fired_at"),
            (RECIPE_AUTO_FIX_CI, "auto_fix_ci_fired_at"),
            (RECIPE_REQUEST_REVIEWER, "request_reviewer_fired_at"),
            (RECIPE_ESCALATE_MERGE_BLOCK, "escalate_merge_block_fired_at"),
        ],
    )
    def test_getters_read_the_correct_field(self, recipe: str, field: str) -> None:
        stamp = datetime(2026, 7, 17, tzinfo=UTC)
        task = _make_task(**{field: stamp})
        assert RECIPE_FIRED_AT_GETTERS[recipe](task) == stamp
        # A row with no latch set reads None (catches a copy-paste field mixup).
        assert RECIPE_FIRED_AT_GETTERS[recipe](_make_task()) is None


class TestRunReviewRecipesRepeatFire:
    """Integration: run_review_recipes wires the burst detector once per tick."""

    def _enqueue_cr_task(self, worktree: Path) -> TicketTask:
        task = _cr_task(
            review_recipes={RECIPE_ADDRESS_REVIEW: True}, worktree_path=worktree
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _rearm_latch(self) -> None:
        """Simulate a fresh changes_requested episode by clearing the latch."""
        store = load_dev_queue()
        store.tasks[0].address_review_fired_at = None
        save_dev_queue(store)

    def test_run_review_recipes_repeat_fire_triggers_attention_on_fifth_tick(
        self, tmp_config_dir: Path, make_git_repo: Any, stub_spawn: _SpawnRecorder
    ) -> None:
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        self._enqueue_cr_task(make_git_repo("repeat-fire"))
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        for i in range(5):
            with freeze_time(base + timedelta(minutes=i)):
                self._rearm_latch()
                _run_review_recipes_and_dispatch(config=_config())
        taken = read_events(event_types=[OrchestratorEventType.PR_ACTION_TAKEN])
        assert len(taken) == 5
        attn = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
        assert len(attn) == 1
        assert attn[0].payload["recipe"] == RECIPE_ADDRESS_REVIEW
        assert attn[0].payload["repeat_fire_count"] == 5

    def test_run_review_recipes_threshold_configurable(
        self, tmp_config_dir: Path, make_git_repo: Any, stub_spawn: _SpawnRecorder
    ) -> None:
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        self._enqueue_cr_task(make_git_repo("threshold"))
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        for i in range(2):
            with freeze_time(base + timedelta(minutes=i)):
                self._rearm_latch()
                _run_review_recipes_and_dispatch(
                    config=_config(review_recipe_repeat_fire_threshold=2)
                )
        attn = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
        assert len(attn) == 1
        assert attn[0].payload["repeat_fire_count"] == 2

    def test_run_review_recipes_repeat_fire_counts_computed_once_per_tick(
        self,
        tmp_config_dir: Path,
        make_git_repo: Any,
        stub_spawn: _SpawnRecorder,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        self._enqueue_cr_task(make_git_repo("once-per-tick"))
        calls: list[dict[str, Any]] = []

        def _spy(**kwargs: Any) -> dict[tuple[str, str, str], int]:
            calls.append(kwargs)
            return _real_detect_repeat_fire_counts(**kwargs)

        monkeypatch.setattr(
            "cw.reconcile.review_recipes.core._detect_repeat_fire_counts", _spy
        )
        _run_review_recipes_and_dispatch(config=_config())
        # One detector call per tick — NOT once per recipe (four recipes run).
        assert len(calls) == 1

    def test_run_review_recipes_repeat_fire_isolated_per_recipe(
        self, tmp_config_dir: Path, make_git_repo: Any, stub_spawn: _SpawnRecorder
    ) -> None:
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        task = self._enqueue_cr_task(make_git_repo("isolated"))
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        with freeze_time(base):
            # 4 prior address_review fires + 4 unrelated auto_fix_ci fires.
            for _ in range(4):
                _record_taken(task.ticket_id, RECIPE_ADDRESS_REVIEW)
            for _ in range(4):
                _record_taken(task.ticket_id, RECIPE_AUTO_FIX_CI)
        with freeze_time(base + timedelta(minutes=1)):
            _run_review_recipes_and_dispatch(config=_config())
        attn = read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
        # Only address_review crossed its threshold; auto_fix_ci counts don't
        # leak into the address_review key.
        assert len(attn) == 1
        assert attn[0].payload["recipe"] == RECIPE_ADDRESS_REVIEW

    # --- #2507: the bound on re-dispatching an unlatched job ------------

    @staticmethod
    def _enqueue_ci_task(
        status: QueueItemStatus = QueueItemStatus.COMPLETED,
    ) -> TicketTask:
        task = _make_task(
            status=status,
            pr_url=_PR_URL,
            review_recipes={RECIPE_AUTO_FIX_CI: True},
            pr_state=_pr_state(attention_state="ci_failing"),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    @staticmethod
    def _fail_every_commit(monkeypatch: pytest.MonkeyPatch) -> None:
        def _boom(_store: DevQueueStore) -> None:
            msg = "permission denied"
            raise OSError(msg)

        monkeypatch.setattr("cw.reconcile.review_recipes._shared.save_dev_queue", _boom)

    @staticmethod
    def _count_requeues(monkeypatch: pytest.MonkeyPatch) -> list[str]:
        from cw.dev_queue import requeue_ticket as real_requeue_ticket

        requeues: list[str] = []

        def _counting_requeue(ticket_id: str, *args: Any, **kwargs: Any) -> Any:
            requeues.append(ticket_id)
            return real_requeue_ticket(ticket_id, *args, **kwargs)

        monkeypatch.setattr("cw.dev_queue.requeue_ticket", _counting_requeue)
        return requeues

    @staticmethod
    def _ticks(base: datetime, count: int) -> None:
        for i in range(count):
            with freeze_time(base + timedelta(seconds=30 * i)):
                _run_review_recipes_and_dispatch(config=_config())

    @pytest.mark.parametrize("recipe", [RECIPE_ADDRESS_REVIEW, RECIPE_AUTO_FIX_CI])
    def test_persistent_commit_failure_spawns_at_most_threshold_workers_per_window(
        self,
        tmp_config_dir: Path,
        make_git_repo: Any,
        stub_spawn: _SpawnRecorder,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        recipe: str,
    ) -> None:
        """#2507 (R3): a commit that fails every tick leaves the latch armed,
        and the bound caps the re-dispatch at ``threshold`` per window; only
        the window sliding resets it. The auto_fix_ci row is RUNNING, so each
        fire is the no-op path and the row stays a candidate every tick."""
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        if recipe == RECIPE_ADDRESS_REVIEW:
            self._enqueue_cr_task(make_git_repo("commit-fails"))
        else:
            self._enqueue_ci_task(QueueItemStatus.RUNNING)
        requeues = self._count_requeues(monkeypatch)
        self._fail_every_commit(monkeypatch)
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)

        with caplog.at_level("INFO", logger="cw.reconcile.review_recipes"):
            self._ticks(base, 8)

        taken = _events(OrchestratorEventType.PR_ACTION_TAKEN)
        assert len(taken) == 5
        assert len(_events(OrchestratorEventType.SESSION_NEEDS_ATTENTION)) == 1
        assert _latch(recipe) is None
        assert caplog.text.count("review_recipe_latch_commit_failed") == 5
        assert caplog.text.count("review_recipe_repeat_fire_bound") >= 3
        assert requeues == []
        if recipe == RECIPE_ADDRESS_REVIEW:
            assert len(stub_spawn.calls) == 5
        else:
            assert {e.payload["queue_row_status"] for e in taken} == {"running"}

        # The window slides: the job dispatches again.
        with freeze_time(base + timedelta(minutes=23)):
            _run_review_recipes_and_dispatch(config=_config())

        assert len(_events(OrchestratorEventType.PR_ACTION_TAKEN)) == 6
        if recipe == RECIPE_ADDRESS_REVIEW:
            assert len(stub_spawn.calls) == 6

    def test_persistent_commit_failure_after_a_requeue_does_not_requeue_again(
        self,
        tmp_config_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2507: for a COMPLETED auto_fix_ci row, the first tick requeues it
        in place; requeue_ticket clears ``pr_url``, so with every commit
        failing the row is no longer a candidate and is never requeued twice."""
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        self._enqueue_ci_task()
        requeues = self._count_requeues(monkeypatch)
        self._fail_every_commit(monkeypatch)

        self._ticks(datetime(2026, 7, 17, 12, 0, tzinfo=UTC), 8)

        assert requeues == ["GEN-1"]
        assert len(_events(OrchestratorEventType.PR_ACTION_TAKEN)) == 1
        row = load_dev_queue().tasks[0]
        assert row.status is QueueItemStatus.PENDING
        assert row.auto_fix_ci_fired_at is None

    def test_refusal_budget_exhaustion_then_blocker_clears(
        self, tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#2507 + #2275: five live-session refusals spend the window's budget;
        once the session ends, a sixth tick inside the window is still
        suppressed, and the first tick after the window slides requeues."""
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        self._enqueue_ci_task()
        monkeypatch.setattr("cw.dev_queue.requeue_ticket", _raise_live_session)
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        self._ticks(base, 5)
        assert len(_events(OrchestratorEventType.PR_ACTION_FAILED)) == 5

        requeued: list[str] = []

        def _requeue_ok(
            ticket_id: str, *_a: object, **_kw: object
        ) -> dict[str, object]:
            requeued.append(ticket_id)
            return {"from_completed_applied": True}

        monkeypatch.setattr("cw.dev_queue.requeue_ticket", _requeue_ok)
        with freeze_time(base + timedelta(minutes=5)):
            _run_review_recipes_and_dispatch(config=_config())
        assert requeued == []
        assert len(_events(OrchestratorEventType.PR_ACTION_TAKEN)) == 5

        with freeze_time(base + timedelta(minutes=23)):
            _run_review_recipes_and_dispatch(config=_config())
        assert requeued == ["GEN-1"]
        assert _latch(RECIPE_AUTO_FIX_CI) is not None

    def test_re_armed_episode_in_a_saturated_window_waits_for_the_window_to_slide(
        self, tmp_config_dir: Path, make_git_repo: Any, stub_spawn: _SpawnRecorder
    ) -> None:
        """#2507 uniform bound: genuine re-armed episodes count too -- five fire
        and page once, a sixth inside the window waits for the window to
        slide."""
        write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
        self._enqueue_cr_task(make_git_repo("rearm-throttle"))
        base = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)
        for i in range(6):
            with freeze_time(base + timedelta(minutes=i)):
                self._rearm_latch()
                _run_review_recipes_and_dispatch(config=_config())

        assert len(stub_spawn.calls) == 5
        assert len(_events(OrchestratorEventType.PR_ACTION_TAKEN)) == 5
        assert len(_events(OrchestratorEventType.SESSION_NEEDS_ATTENTION)) == 1
        assert _latch(RECIPE_ADDRESS_REVIEW) is None

        with freeze_time(base + timedelta(minutes=26)):
            _run_review_recipes_and_dispatch(config=_config())
        assert len(stub_spawn.calls) == 6


class TestAttentionConstantsTypedAsPrAttentionState:
    """GitHub #1613 -- drift guard: _shared.py's four _ATTENTION_* constants
    must be annotated PrAttentionState (not bare str), so a typo in any of
    them is a type error, not a silently-never-matching runtime comparison.
    """

    def test_attention_constant_values_are_pr_attention_state_members(self) -> None:
        """Value-level guard (mirrors test_board.py's set-comparison shape).
        Catches PrAttentionState losing/renaming a member (mutation a). Does
        NOT catch a reverted-to-str/dropped annotation (mutation b) -- see
        the annotation-level guard below, per GitHub #1613's R4.
        """
        values = {
            _shared._ATTENTION_CHANGES_REQUESTED,
            _shared._ATTENTION_CI_FAILING,
            _shared._ATTENTION_NO_REVIEWER,
            _shared._ATTENTION_MERGE_BLOCKED,
        }
        assert values <= set(get_args(PrAttentionState))

    @pytest.mark.parametrize(
        "name",
        [
            "_ATTENTION_CHANGES_REQUESTED",
            "_ATTENTION_CI_FAILING",
            "_ATTENTION_NO_REVIEWER",
            "_ATTENTION_MERGE_BLOCKED",
        ],
    )
    def test_attention_constant_annotated_as_pr_attention_state(
        self, name: str
    ) -> None:
        """Annotation-level guard: catches mutation (b) -- a reverted-to-str
        or dropped annotation -- which the value-level guard above cannot
        see (the runtime string value is unchanged either way).

        _shared.py carries `from __future__ import annotations`, so its raw
        __annotations__ values are unevaluated source strings, not type
        objects. `typing.get_type_hints(_shared)` can't be called on the
        whole module directly: other module-level names (e.g.
        RECIPE_FIRED_AT_GETTERS) are annotated with TYPE_CHECKING-only
        forward refs (Callable, datetime, TicketTask) that are genuinely
        undefined at runtime, so a whole-module resolution raises NameError
        before it reaches our four names. Scoping resolution to a throwaway
        stub carrying only *name*'s raw annotation string, resolved against
        the real module's namespace, resolves exactly the annotation we
        need without requiring those unrelated forward refs.
        """
        raw = _shared.__annotations__
        assert name in raw, f"{name} has no annotation at all (bare constant)"
        stub = type("_AnnotationStub", (), {"__annotations__": {name: raw[name]}})
        resolved = typing.get_type_hints(stub, globalns=vars(_shared))[name]
        assert resolved == PrAttentionState, (
            f"{name} must be annotated PrAttentionState, resolved {resolved!r}"
        )


# --- fix_agent recipe (#2017) ----------------------------------------------


def _make_fix_client(
    make_git_repo: Callable[..., Path], tmp_path: Path, name: str = "acme"
) -> ClientConfig:
    """ClientConfig whose workspace_path is a real git repo.

    ``create_worktree`` actually walks this repo with git, so ``_make_client``'s
    bare-mkdir workspace (tests/test_spawn.py) cannot stand in here. Combines
    that helper's shape with the ``ClientConfig(worktree_base=...)`` pattern
    precedented in tests/test_worktree_lifecycle.py.
    """
    repo = make_git_repo(f"{name}-main")
    return ClientConfig(
        name=name,
        workspace_path=repo,
        default_branch="main",
        worktree_base=tmp_path / "wt",
    )


def _seed_bare_origin_with_main(client: ClientConfig) -> None:
    """Give *client*'s repo a real bare origin carrying just ``main``.

    The preamble every fix_agent git fixture starts from (#2209): init the bare
    origin, wire it up as ``origin``, and land ``shared.txt`` on ``main`` so a
    later main-side edit of the same file can conflict for real. Factored out of
    ``_seed_origin``/``_seed_origin_renamed_upstream`` rather than copied a
    fourth time; ``tests/test_reconcile_fix_dispatch.py`` imports it directly
    for its own end-to-end fixtures.
    """
    repo = client.workspace_path
    init_bare_origin(repo)
    (repo / "shared.txt").write_text("base\n", encoding="utf-8")
    git_in(repo, "add", "shared.txt")
    git_in(repo, "commit", "-m", "base file")
    git_in(repo, "push", "origin", "main")


def _seed_origin(client: ClientConfig, branch: str) -> None:
    """Give *client*'s repo a real bare origin carrying main and *branch*.

    Reproduces the ONLY git state ``dispatch_fix_agent`` can legitimately
    observe: its caller contract (auto-dev-review.md Step 3b) guarantees the
    implementation branch is already pushed, and Step 1's cleanup deletes only
    the *local* ref. So local ``refs/heads/<branch>`` is absent while
    ``origin/<branch>`` carries real history.
    """
    repo = client.workspace_path
    _seed_bare_origin_with_main(client)

    git_in(repo, "checkout", "-b", branch)
    (repo / "shared.txt").write_text("branch side\n", encoding="utf-8")
    git_in(repo, "add", "shared.txt")
    git_in(repo, "commit", "-m", "impl commit")
    git_in(repo, "push", "origin", branch)

    git_in(repo, "checkout", "main")
    git_in(repo, "branch", "-D", branch)
    git_in(repo, "fetch", "origin")


def _advance_origin_main(client: ClientConfig, relpath: str, content: str) -> None:
    """Land one more commit on origin/main after ``_seed_origin``."""
    repo = client.workspace_path
    (repo / relpath).write_text(content, encoding="utf-8")
    git_in(repo, "add", relpath)
    git_in(repo, "commit", "-m", f"main advances {relpath}")
    git_in(repo, "push", "origin", "main")
    git_in(repo, "fetch", "origin")


_FIX_PROMPT_TEXT = "fix the MUST_FIX items\n"


def _expected_fix_prompt(
    client: ClientConfig, branch: str, rest: str = _FIX_PROMPT_TEXT
) -> str:
    """Expected fix prompt: the worktree preamble wording, then ``rest`` (#3957).

    The preamble is spelled out literally here so the test pins its wording.
    """
    wt = worktree_path_for(client, branch)
    preamble = (
        "You are already isolated: cw started this session inside its own git "
        f"worktree, `{wt}`. The background-session instruction to call "
        "`EnterWorktree` before editing does not apply here, even though this path "
        "is not under `.claude/worktrees/`. Edit, commit and push in this directory. "
        "`EnterWorktree` is denied for cw workers; do not call it or create another "
        "worktree."
    )
    return f"{preamble}\n\n{HOST_KILL_SENTENCE}\n\n{rest}"


def test_fix_agent_prompt_carries_the_host_kill_rule(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#4062: the fix agent is headless=False, so the prompt is its only guard.

    The rule rides the outermost preamble, so the caller's prompt (which ends
    with the Health Check block) still ends the built prompt.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    _seed_origin(client, "dev/2017")
    _seed_fix_parent_session(client, "parent-session")

    dispatch_fix_agent(
        client=client,
        branch="dev/2017",
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    prompt = stub_spawn.calls[0]["prompt"]
    assert HOST_KILL_SENTENCE in prompt
    assert prompt.endswith(_FIX_PROMPT_TEXT)


def _seed_fix_parent_session(client: ClientConfig, session_id: str) -> None:
    """Seed a real Session so dispatch_fix_agent's find_session_by_id(parent)
    resolution (#2149) resolves *session_id* instead of silently falling back
    to the unresolvable-parent path (parent=None + friction note).
    """
    from cw.config import save_state
    from cw.models import CwState, Session

    save_state(
        CwState(
            sessions=[
                Session(
                    id=session_id,
                    name=f"{client.name}/review/2017",
                    client=client.name,
                    purpose=SessionPurpose.IMPL,
                    workspace_path=client.workspace_path,
                    status=SessionStatus.COMPLETED,
                )
            ]
        )
    )


def test_dispatch_fix_agent_provisions_worktree_and_spawns(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """Happy path: local ref absent, origin/<branch> present -> provision + spawn."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")

    session_id = dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert session_id == "spawned-session-id"
    assert len(stub_spawn.calls) == 1
    call = stub_spawn.calls[0]
    assert call["headless"] is False
    assert call["purpose"] is SessionPurpose.FIX
    assert call["ticket_id"] == "2017"
    assert call["lane"] == "default"
    assert call["parent"] == "parent-session"
    assert call["label"] == "fix-2017"
    assert call["prompt"] == _expected_fix_prompt(client, branch)
    assert call["worktree"] == worktree_path_for(client, branch)
    assert call["worktree"].exists()


def test_dispatch_fix_agent_no_task_kwarg(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """No ``task=`` kwarg: task.attempts and lane occupancy stay untouched."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert "task" not in stub_spawn.calls[0]


@pytest.mark.parametrize(
    ("row_base", "expected"),
    [("epic/x", "epic/x"), (None, "main")],
    ids=["based-row", "null-row-client-default"],
)
def test_dispatch_fix_agent_spawns_with_the_rows_base(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    row_base: str | None,
    expected: str,
) -> None:
    """RFC 0020 S3b: the fix session's context base is the row's, else default."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    git_in(client.workspace_path, "push", "origin", "main:refs/heads/epic/x")
    git_in(client.workspace_path, "fetch", "origin")
    _seed_fix_parent_session(client, "parent-session")

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
        task=_make_task(ticket_id="2017", client="acme", base_branch=row_base),
    )

    (call,) = stub_spawn.calls
    assert call["base_branch"] == expected
    assert "task" not in call


@pytest.mark.parametrize(
    ("row_base", "expected"),
    [("epic/x", "epic/x"), (None, "main")],
    ids=["based-row", "null-row-client-default"],
)
def test_address_review_dispatch_spawns_with_the_rows_base(
    tmp_config_dir: Path,
    make_git_repo: Any,
    stub_spawn: _SpawnRecorder,
    row_base: str | None,
    expected: str,
) -> None:
    """RFC 0020 S3b: the address-review job carries the row's base to the spawn."""
    write_clients_yaml(ClientSpec("acme", tmp_config_dir, default_branch="main"))
    worktree = make_git_repo(f"address-base-{expected.replace('/', '-')}")
    task = _cr_task(
        worktree_path=worktree,
        base_branch=row_base,
        pr_state=_pr_state(
            state="OPEN",
            attention_state="changes_requested",
            review_decision="CHANGES_REQUESTED",
        ),
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidates = [_candidate_for(task)]
    clients = load_effective_clients()
    jobs = _act_address_review(
        candidates,
        clients=clients,
        repo_slugs=capture_repo_slugs(candidates, clients=clients),
    )
    assert [job.base_branch for job in jobs] == [expected]
    _dispatch_address_review_jobs(jobs)

    (call,) = stub_spawn.calls
    assert call["base_branch"] == expected


def test_dispatch_fix_agent_resumes_pushed_branch(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """Re-dispatch reuses the existing worktree, never StaleWorktreeError."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    kwargs: dict[str, Any] = {
        "client": client,
        "branch": branch,
        "prompt": _FIX_PROMPT_TEXT,
        "label": "fix-2017",
        "ticket_id": "2017",
        "lane": "default",
        "parent": "parent-session",
    }

    dispatch_fix_agent(**kwargs)
    wt = worktree_path_for(client, branch)
    assert wt.exists()

    dispatch_fix_agent(**kwargs)

    assert len(stub_spawn.calls) == 2
    assert stub_spawn.calls[1]["worktree"] == wt


def test_dispatch_fix_agent_fast_forwards_behind_worktree(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#2213: a reused worktree behind an already-fetched tracking ref is
    fast-forwarded by ``create_worktree`` instead of tripping the HEAD check."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    worktree = create_worktree(client, branch, allow_dirty_reuse=True)
    old_sha = git_in(worktree, "rev-parse", "HEAD")

    origin = Path(git_in(client.workspace_path, "remote", "get-url", "origin"))
    new_sha = push_commit_to_origin(origin, branch, tmp_path / "side", "upstream.txt")
    # Load-bearing: without this fetch the workspace's tracking ref still equals
    # the worktree's HEAD, ``_resolve_fix_remote_ref`` resolves to that stale
    # ref, the HEAD-equals-remote check passes today, and this test is vacuous.
    git_in(client.workspace_path, "fetch", "origin")
    assert new_sha != old_sha
    assert git_in(worktree, "rev-parse", "HEAD") == old_sha

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert len(stub_spawn.calls) == 1
    assert git_in(worktree, "rev-parse", "HEAD") == new_sha
    # A refresh that worked leaves no friction note behind.
    assert "Friction note" not in str(stub_spawn.calls[0]["prompt"])
    # Round 6: the fast-forward left exactly one audit event, attributed to the
    # dispatching ticket (the fix-agent path threads its ``ticket_id`` through).
    (event,) = read_events(event_types=[OrchestratorEventType.WORKTREE_FAST_FORWARDED])
    assert event.correlation_id == "2017"
    assert event.payload["ticket_id"] == "2017"
    assert event.payload["branch"] == branch
    assert event.payload["old_sha"] == old_sha
    assert event.payload["new_sha"] == new_sha


@pytest.mark.parametrize("worktree_is", ["in-sync", "behind"])
@pytest.mark.parametrize("source", ["roster", "state", "unreadable-roster"])
def test_dispatch_fix_agent_refuses_an_occupied_worktree_and_mutates_nothing(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    source: str,
    worktree_is: str,
) -> None:
    """#2213 round 4: a refresh refusal for a live occupant must stop EVERY
    later mutation on the fix-agent path, not just the fast-forward.

    Before, ``create_worktree`` declined to fast-forward and dispatch then went
    on regardless: ``git fetch origin``, a merge of ``origin/main`` INTO the
    occupied worktree, and a spawn onto it. ``origin/main`` has moved here, so
    any of those is observable: the worktree fingerprint (HEAD, index, every
    file's bytes) and the workspace's ``origin/main`` tracking ref must all be
    exactly as they were, and nothing is spawned.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    worktree = create_worktree(client, branch, allow_dirty_reuse=True)
    origin = Path(git_in(client.workspace_path, "remote", "get-url", "origin"))
    if worktree_is == "behind":
        push_commit_to_origin(origin, branch, tmp_path / "side", "upstream.txt")
        git_in(client.workspace_path, "fetch", "origin")
    # origin/main moves on AFTER the workspace last fetched: a dispatch-level
    # ``git fetch origin`` would advance the tracking ref, and the merge that
    # follows it would put a merge commit on the worktree's HEAD.
    push_commit_to_origin(origin, "main", tmp_path / "side-main", "main-only.txt")
    occupy_worktree(client, worktree, source)
    main_ref = "refs/remotes/origin/main"
    main_before = git_in(client.workspace_path, "rev-parse", main_ref)
    before = tree_fingerprint(worktree)

    with pytest.raises(HookContextConflictError) as excinfo:
        dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2017",
            ticket_id="2017",
            lane="default",
            parent="parent-session",
        )

    assert tree_fingerprint(worktree) == before
    assert git_in(client.workspace_path, "rev-parse", main_ref) == main_before
    assert stub_spawn.calls == []
    # Round 5: the transient conflict is raised FROM the typed refusal that
    # ``create_worktree`` now raises, not from a flag the caller remembered to
    # check -- so no later step of this function can run without it.
    cause = excinfo.value.__cause__
    assert isinstance(cause, WorktreeOccupiedError)
    assert cause.path == worktree
    message = str(excinfo.value)
    assert str(worktree) in message
    assert branch in message
    assert "HEAD may already have moved" in message
    assert "nothing further was spawned or dispatched into it" in message
    # The reason is named: which occupant, or that it could not be ruled out.
    assert {
        "roster": "live daemon worker",
        "state": "live session",
        "unreadable-roster": "roster unreadable",
    }[source] in message


def test_dispatch_fix_agent_proceeds_past_unsaved_work_alone(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """Control for the refusal test: only a LIVE occupant stops the dispatch.
    Unsaved work refuses the fast-forward, but this path legitimately reuses a
    worktree carrying a prior stage's churn (``allow_dirty_reuse``), so the
    dispatch goes ahead and the churn survives."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    worktree = create_worktree(client, branch, allow_dirty_reuse=True)
    churn = worktree / "uv.lock"
    churn.write_text("churn from the prior stage\n", encoding="utf-8")

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert len(stub_spawn.calls) == 1
    assert churn.read_text(encoding="utf-8") == "churn from the prior stage\n"


def test_dispatch_fix_agent_reports_failed_refresh_fetch_in_friction_note(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2213 round 3: unlike ``create_worktree``, this caller has a friction
    surface (the prompt prefix), so a failed refresh fetch is named there --
    worktree and reason -- alongside the log line, and the dispatch proceeds."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    worktree = create_worktree(client, branch, allow_dirty_reuse=True)
    # In sync with origin, so the HEAD check passes even though the refresh
    # fetch (patched) fails; only the dispatch's own real ``git fetch`` runs.
    patch_worktree(
        monkeypatch,
        "fetch_feature_branch",
        lambda _c, _b: FetchResult(
            FetchOutcome.FAILED, "rc=128: fatal: Could not read from remote repository."
        ),
    )

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert len(stub_spawn.calls) == 1
    prompt = str(stub_spawn.calls[0]["prompt"])
    note = next(
        line for line in prompt.splitlines() if line.startswith("_Friction note:")
    )
    assert str(worktree) in note
    assert f"origin/{branch}" in note
    assert "fetch" in note
    # Round 5: the note says WHY, not just that the fetch failed.
    assert "Could not read from remote repository" in note
    assert prompt.endswith(_FIX_PROMPT_TEXT)


def test_dispatch_fix_agent_verifies_head_before_merge(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worktree whose HEAD matches no candidate ref aborts before any spawn.

    Since #2209 there is no standalone post-hoc HEAD check to trip — the ladder
    IS the check. The detached ``stale`` worktree has no upstream, and the only
    candidate that exists (``origin/dev/2017``, pushed by ``_seed_origin``) has
    a tip that is not this HEAD, so it is skipped rather than raised on and the
    ladder exhausts.
    """
    from cw.reconcile.review_recipes import fix_agent as fix_agent_mod

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)

    stale = tmp_path / "stale-wt"
    git_in(client.workspace_path, "worktree", "add", "--detach", str(stale), "main")
    monkeypatch.setattr(
        fix_agent_mod, "create_worktree", lambda *_args, **_kwargs: stale
    )

    with pytest.raises(
        RemoteRefUnresolvedError, match="no upstream configured"
    ) as excinfo:
        fix_agent_mod.dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2017",
            ticket_id="2017",
            lane="default",
            parent="parent-session",
        )

    assert "origin/dev/2017" in str(excinfo.value)
    assert stub_spawn.calls == []


def _merge_argv_recorder(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Record every ``_run_git`` argv the fix agent issues (real git still runs)."""
    from cw.reconcile.review_recipes import fix_agent as fix_agent_mod

    real_run_git = fix_agent_mod._run_git
    calls: list[tuple[str, ...]] = []

    def _record(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return real_run_git(*args, **kwargs)

    monkeypatch.setattr(fix_agent_mod, "_run_git", _record)
    return calls


def _no_merge_issued(calls: list[tuple[str, ...]]) -> bool:
    return not [args for args in calls if args and args[0] == "merge"]


def test_dispatch_fix_agent_merge_conflict_blocks(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2979: a would-conflict main raises with nothing merged, worktree untouched."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    _advance_origin_main(client, "shared.txt", "main side\n")
    calls = _merge_argv_recorder(monkeypatch)

    with pytest.raises(BaseMergeConflictError) as excinfo:
        dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2017",
            ticket_id="2017",
            lane="default",
            parent="parent-session",
        )

    assert str(excinfo.value) == (
        f"dispatch_fix_agent: merging origin/main into {branch} would conflict; "
        "nothing was merged and the worktree is untouched. Conflicting files:\n"
        "shared.txt"
    )
    assert stub_spawn.calls == []
    assert _no_merge_issued(calls)
    wt = worktree_path_for(client, branch)
    status = _git_sandbox.run("status", "--porcelain", cwd=str(wt))
    assert status.stdout.strip() == ""
    merge_head = _git_sandbox.run(
        "rev-parse", "--verify", "-q", "MERGE_HEAD", cwd=str(wt), check=False
    )
    assert merge_head.returncode != 0


def test_dispatch_fix_agent_does_not_merge_a_clean_main(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2979: a branch merely behind a clean main is NOT merged; the spawn runs."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    _advance_origin_main(client, "sibling.txt", "merged sibling\n")
    wt = worktree_path_for(client, branch)
    calls = _merge_argv_recorder(monkeypatch)

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert len(stub_spawn.calls) == 1
    assert stub_spawn.calls[0]["prompt"] == _expected_fix_prompt(client, branch)
    assert not (wt / "sibling.txt").exists()
    assert (wt / "shared.txt").read_text(encoding="utf-8") == "branch side\n"
    assert git_in(wt, "rev-parse", "HEAD") == git_in(wt, "rev-parse", "origin/dev/2017")
    assert _no_merge_issued(calls)


def test_dispatch_fix_agent_spawns_an_already_merged_branch_without_a_merge(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    calls = _merge_argv_recorder(monkeypatch)

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert stub_spawn.calls[0]["prompt"] == _expected_fix_prompt(client, branch)
    assert _no_merge_issued(calls)


def test_dispatch_fix_agent_spawns_with_a_note_when_the_probe_is_unavailable(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2979: a probe that cannot tell leaves the branch as is and says so."""
    from cw.merge_probe import MergeProbe
    from cw.reconcile.review_recipes import fix_agent as fix_agent_mod

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    _advance_origin_main(client, "shared.txt", "main side\n")
    monkeypatch.setattr(
        fix_agent_mod,
        "probe_default_merge",
        lambda _wt, _base: MergeProbe(
            "unavailable", None, (), "git merge-tree exited 129"
        ),
    )
    calls = _merge_argv_recorder(monkeypatch)

    fix_agent_mod.dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    assert stub_spawn.calls[0]["prompt"] == _expected_fix_prompt(
        client,
        branch,
        rest=(
            "_Friction note: could not check whether origin/main conflicts with "
            f"{branch} (git merge-tree exited 129); no merge was attempted and the "
            f"branch was left as is_\n\n{_FIX_PROMPT_TEXT}"
        ),
    )
    assert _no_merge_issued(calls)


def test_dispatch_fix_agent_conflict_with_no_named_files_says_so(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cw.merge_probe import MergeProbe
    from cw.reconcile.review_recipes import fix_agent as fix_agent_mod

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    monkeypatch.setattr(
        fix_agent_mod,
        "probe_default_merge",
        lambda _wt, _base: MergeProbe("conflict", "a" * 40, (), ""),
    )

    with pytest.raises(CwError, match=r"Conflicting files:\n\(none reported\)$"):
        fix_agent_mod.dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2017",
            ticket_id="2017",
            lane="default",
            parent="parent-session",
        )
    assert stub_spawn.calls == []


def test_dispatch_fix_agent_propagates_spawn_cwerror(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """A spawn CwError propagates (deliberate deviation from address_review)."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")

    def _boom(**_kwargs: Any) -> None:
        msg = "daemon never adopted the worker"
        raise CwError(msg)

    stub_spawn.side_effect = _boom

    with pytest.raises(CwError, match="daemon never adopted the worker"):
        dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2017",
            ticket_id="2017",
            lane="default",
            parent="parent-session",
        )


def _seed_live_session_context(client: ClientConfig, branch: str) -> Path:
    """Provision the fix branch's worktree and point its hook context at a live
    session, reproducing what a resident REVIEW session leaves behind.

    Fixture shape mirrors tests/test_spawn.py's own
    ``test_daemon_overwrite_raises_when_context_references_live_session``: a
    real ACTIVE Session in cw state plus a hand-written ``cw-context.json``
    naming it.
    """
    from cw.config import save_state
    from cw.models import CwState, Session, SessionOrigin, SessionStatus
    from cw.worktree import create_worktree

    save_state(
        CwState(
            sessions=[
                Session(
                    id="live1234",
                    name=f"{client.name}/auto-dev/2017",
                    client=client.name,
                    purpose=SessionPurpose.IMPL,
                    origin=SessionOrigin.DAEMON,
                    status=SessionStatus.ACTIVE,
                    workspace_path=client.workspace_path,
                )
            ]
        )
    )
    worktree = create_worktree(client, branch, allow_dirty_reuse=True)
    claude_dir = worktree / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "cw-context.json").write_text(
        json.dumps(
            {
                "session_id": "live1234",
                "session_name": f"{client.name}/auto-dev/2017",
                "client": client.name,
                "purpose": "impl",
                "ticket_id": "2017",
                "headless": True,
            }
        ),
        encoding="utf-8",
    )
    return worktree


def test_dispatch_fix_agent_refuses_live_worktree_before_mutating(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    tmp_config_dir: Path,
) -> None:
    """R22/R23: the live-session refusal happens before any worktree mutation.

    Deliberately does NOT stub ``spawn_create_impl`` -- the whole point is to
    exercise the real ``_write_hook_context`` guard that every other test in
    this block stubs past, which is the coverage gap #2017's own fix loop fell
    into. ``origin/main`` is advanced first so a merge that *did* run would be
    visible in the worktree; asserting HEAD and the working tree are untouched
    is what proves the refusal preceded the fetch/merge.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _advance_origin_main(client, "sibling.txt", "merged sibling\n")
    worktree = _seed_live_session_context(client, branch)
    head_before = git_in(worktree, "rev-parse", "HEAD")
    log_before = git_in(worktree, "log", "--oneline")
    status_before = git_in(worktree, "status", "--porcelain")

    with pytest.raises(HookContextConflictError, match="live1234"):
        dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2017",
            ticket_id="2017",
            lane="default",
            parent="live1234",
        )

    assert git_in(worktree, "rev-parse", "HEAD") == head_before
    assert git_in(worktree, "log", "--oneline") == log_before
    assert git_in(worktree, "status", "--porcelain") == status_before
    assert not (worktree / "sibling.txt").exists()


@pytest.mark.parametrize(
    ("context_text", "session_status"),
    [
        pytest.param(
            '{"session_id": "live1234"}',
            SessionStatus.COMPLETED,
            id="writer_went_terminal",
        ),
        pytest.param('{"session_id": "live1234"}', None, id="session_unknown_to_cw"),
        pytest.param('{"client": "acme"}', None, id="context_names_no_session"),
        pytest.param("{not json", None, id="context_unparseable"),
    ],
)
def test_dispatch_fix_agent_pre_check_lets_a_free_worktree_through(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    tmp_config_dir: Path,
    stub_spawn: _SpawnRecorder,
    context_text: str,
    session_status: SessionStatus | None,
) -> None:
    """The pre-check refuses only a genuinely live holder.

    The happy path of the R21 handoff IS this: the REVIEW session named in the
    hook context has gone terminal by the time the reconcile tick dispatches. A
    pre-check that refused any of these would deadlock the fix loop outright, so
    each tolerance branch is pinned rather than left to the guard's own reading.
    """
    from cw.config import save_state
    from cw.models import CwState, Session, SessionOrigin
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent
    from cw.worktree import create_worktree

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    sessions = (
        []
        if session_status is None
        else [
            Session(
                id="live1234",
                name=f"{client.name}/auto-dev/2017",
                client=client.name,
                purpose=SessionPurpose.IMPL,
                origin=SessionOrigin.DAEMON,
                status=session_status,
                workspace_path=client.workspace_path,
            )
        ]
    )
    save_state(CwState(sessions=sessions))
    worktree = create_worktree(client, branch, allow_dirty_reuse=True)
    claude_dir = worktree / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "cw-context.json").write_text(context_text, encoding="utf-8")

    dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="review-sess",
    )

    assert len(stub_spawn.calls) == 1


def test_dispatch_fix_agent_records_session_spawned_event(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """R24 MUST_FIX: a successful dispatch leaves a durable spawn audit trail."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")

    session_id = dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )

    events = read_events(event_types=[OrchestratorEventType.SESSION_SPAWNED])
    assert len(events) == 1
    assert events[0].correlation_id == "2017"
    assert events[0].payload == {
        "ticket_id": "2017",
        "client": client.name,
        "session_id": session_id,
        "lane": "default",
    }
    # Guards the exact regression R24 names: a ClientConfig object here would
    # break event JSON serialization and this package's identity convention.
    assert events[0].payload["client"] == "acme"


_FIX_FETCH = ("fetch", "origin")
_FIX_FETCH_TIMED_OUT = "git fetch origin timed out"


def _stub_fix_fetch(
    monkeypatch: pytest.MonkeyPatch, outcome: BaseException | None
) -> list[object]:
    """Patch the gate's ``_run_git``: the fix agent's bare ``fetch origin`` hits
    *outcome* (raised, or real git when None); every other call runs real git.

    Returns the ``timeout`` each bare fetch was given.
    """
    import cw.worktree._tick_fetch as tick_fetch_mod

    real = tick_fetch_mod._run_git
    timeouts: list[object] = []

    def _fake(
        *args: str, cwd: Path, check: bool = True, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        if args == _FIX_FETCH:
            timeouts.append(timeout)
            if outcome is not None:
                raise outcome
        return real(*args, cwd=cwd, check=check, timeout=timeout)

    monkeypatch.setattr(tick_fetch_mod, "_run_git", _fake)
    return timeouts


def _dispatch_fix(client: ClientConfig, branch: str) -> str:
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    return dispatch_fix_agent(
        client=client,
        branch=branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2017",
        ticket_id="2017",
        lane="default",
        parent="parent-session",
    )


def _fix_fetch_warnings(caplog: pytest.LogCaptureFixture, reason: str) -> int:
    return sum(
        1
        for r in caplog.records
        if r.levelname == "WARNING"
        and "freshness_check_skip" in r.getMessage()
        and reason in r.getMessage()
    )


def test_dispatch_fix_agent_degrades_when_the_gated_fetch_times_out(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """#2910: a timed-out fix-agent fetch probes the existing tracking ref and
    spawns with a friction note; it never raises, so the caller's
    ``_stamp_dispatch_failure`` / conflict escalation never sees it."""
    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    _stub_fix_fetch(monkeypatch, GitTimeoutError(_FIX_FETCH_TIMED_OUT))
    clock = FakeClock()
    gate = TickFetchGate(warned=set(), clock=clock)

    dispatches = 2

    with caplog.at_level("WARNING"):
        for _ in range(dispatches):
            with gate.tick():
                session_id = _dispatch_fix(client, branch)
            clock.advance(gate.backoff_s)

    assert session_id == "spawned-session-id"
    assert len(stub_spawn.calls) == dispatches
    prompt = stub_spawn.calls[0]["prompt"]
    assert isinstance(prompt, str)
    assert prompt == _expected_fix_prompt(
        client,
        branch,
        rest=(
            "_Friction note: fetch of origin did not complete "
            f"({_FIX_FETCH_TIMED_OUT}); "
            "the conflict check against origin/main used the possibly stale local "
            f"tracking ref_\n\n{_FIX_PROMPT_TEXT}"
        ),
    )
    assert "merged against" not in prompt
    # Same-reason dedup only: advancing by ``backoff_s`` makes dispatch 2 a second
    # real timeout (at the real tick cadence it would be a backoff skip).
    assert _fix_fetch_warnings(caplog, _FIX_FETCH_TIMED_OUT) == 1
    assert (client.name, FetchOutcome.FAILED, _FIX_FETCH_TIMED_OUT) in gate.warned


def test_dispatch_fix_agent_degrades_when_the_gate_skips_the_fetch(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    # Already in the local tracking ref: the probe reads what is there, and a
    # clean main is not merged (#2979).
    _advance_origin_main(client, "sibling.txt", "merged sibling\n")
    timeouts = _stub_fix_fetch(monkeypatch, None)
    gate = TickFetchGate(warned=set(), clock=FakeClock())
    gate.budget_s = 0.0

    with gate.tick():
        _dispatch_fix(client, branch)

    assert timeouts == []  # the gate declined before git ran
    assert len(stub_spawn.calls) == 1
    prompt = stub_spawn.calls[0]["prompt"]
    assert isinstance(prompt, str)
    assert "fetch skipped: tick fetch budget spent" in prompt
    wt = worktree_path_for(client, branch)
    assert not (wt / "sibling.txt").exists()


def test_dispatch_fix_agent_carries_both_notes_in_one_slot(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2979: a degraded fetch AND an unavailable probe: fetch note first, one space."""
    from cw.merge_probe import MergeProbe
    from cw.reconcile.review_recipes import fix_agent as fix_agent_mod

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    _stub_fix_fetch(monkeypatch, GitTimeoutError(_FIX_FETCH_TIMED_OUT))
    monkeypatch.setattr(
        fix_agent_mod,
        "probe_default_merge",
        lambda _wt, _base: MergeProbe("unavailable", None, (), "x"),
    )
    gate = TickFetchGate(warned=set(), clock=FakeClock())

    with gate.tick():
        _dispatch_fix(client, branch)

    prompt = stub_spawn.calls[0]["prompt"]
    assert prompt == _expected_fix_prompt(
        client,
        branch,
        rest=(
            "_Friction note: fetch of origin did not complete "
            f"({_FIX_FETCH_TIMED_OUT}); "
            "the conflict check against origin/main used the possibly stale local "
            "tracking ref could not check whether origin/main conflicts with "
            f"{branch} (x); no merge was attempted and the branch was left as is_"
            f"\n\n{_FIX_PROMPT_TEXT}"
        ),
    )


_GATE_TIMED_OUT = "git fetch origin main --quiet timed out"


def _gate_and_fix_agent_calls(
    client: ClientConfig, *, fix_agent_first: bool
) -> tuple[Callable[[], str], ...]:
    """The freshness gate's and the fix agent's fetches, each returning its reason
    or friction note, in the order a parametrized test asks for."""
    from cw.reconcile.review_recipes.fix_agent import _fetch_origin_bounded
    from cw.worktree import _fetch_default_branch, _git_dir

    git_dir = _git_dir(client)

    def _freshness() -> str:
        return (
            _fetch_default_branch(client.name, client.default_branch, git_dir).reason
            or ""
        )

    def _fix_agent() -> str:
        return _fetch_origin_bounded(client) or ""

    return (_fix_agent, _freshness) if fix_agent_first else (_freshness, _fix_agent)


@pytest.mark.parametrize("fix_agent_first", [True, False])
def test_a_gate_skip_is_warned_once_across_the_gate_and_the_fix_agent(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fix_agent_first: bool,
) -> None:
    """#2910: with real ``_run_git`` messages, the two callers' timeouts are
    distinct dedup keys (their argv differ), and the second caller in a tick is
    skipped by the per-client backoff. That skip reason is warned once across
    both callers, whichever runs first."""
    from cw.worktree._tick_fetch import BACKOFF_SKIP_REASON

    client = _make_fix_client(make_git_repo, tmp_path)
    clock = FakeClock()
    run = hanging_run(clock)
    monkeypatch.setattr("cw.worktree._git.subprocess.run", run)
    gate = TickFetchGate(warned=set(), clock=clock)  # default backoff: not zeroed
    first, second = _gate_and_fix_agent_calls(client, fix_agent_first=fix_agent_first)
    first_reason = _FIX_FETCH_TIMED_OUT if fix_agent_first else _GATE_TIMED_OUT
    other_reason = _GATE_TIMED_OUT if fix_agent_first else _FIX_FETCH_TIMED_OUT

    with caplog.at_level("WARNING"), gate.tick():
        assert first_reason in first()
        assert BACKOFF_SKIP_REASON in second()

    assert len(run.argv) == 1  # the second caller never reached git
    assert _fix_fetch_warnings(caplog, first_reason) == 1
    assert _fix_fetch_warnings(caplog, BACKOFF_SKIP_REASON) == 1
    assert _fix_fetch_warnings(caplog, other_reason) == 0  # never attempted
    assert gate.warned == {
        (client.name, FetchOutcome.FAILED, first_reason),
        (client.name, FetchOutcome.FAILED, BACKOFF_SKIP_REASON),
    }
    assert _FIX_FETCH_TIMED_OUT != _GATE_TIMED_OUT


@pytest.mark.parametrize("fix_agent_first", [True, False])
def test_a_budget_skip_is_warned_once_across_the_gate_and_the_fix_agent(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fix_agent_first: bool,
) -> None:
    """#2910: a spent tick budget skips both callers with the same fixed reason,
    warned once across them, whichever runs first."""
    from cw.worktree._tick_fetch import BUDGET_SKIP_REASON

    client = _make_fix_client(make_git_repo, tmp_path)
    clock = FakeClock()
    run = hanging_run(clock)
    monkeypatch.setattr("cw.worktree._git.subprocess.run", run)
    gate = TickFetchGate(warned=set(), clock=clock)
    gate.budget_s = 0.0
    calls = _gate_and_fix_agent_calls(client, fix_agent_first=fix_agent_first)

    with caplog.at_level("WARNING"), gate.tick():
        outcomes = [call() for call in calls]

    assert all(BUDGET_SKIP_REASON in outcome for outcome in outcomes)
    assert run.argv == []  # the gate declined before git ran
    assert _fix_fetch_warnings(caplog, BUDGET_SKIP_REASON) == 1
    assert gate.warned == {(client.name, FetchOutcome.FAILED, BUDGET_SKIP_REASON)}


def test_dispatch_fix_agent_still_raises_a_non_timeout_fetch_error(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    _stub_fix_fetch(
        monkeypatch, WorktreeError("Git command failed: git fetch origin\nfatal: x")
    )

    with (
        TickFetchGate(warned=set(), clock=FakeClock()).tick(),
        pytest.raises(WorktreeError) as excinfo,
    ):
        _dispatch_fix(client, branch)

    assert not isinstance(excinfo.value, GitTimeoutError)
    assert stub_spawn.calls == []


def test_dispatch_fix_agent_fetch_is_unbounded_outside_a_tick(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2017"
    _seed_origin(client, branch)
    _seed_fix_parent_session(client, "parent-session")
    timeouts = _stub_fix_fetch(monkeypatch, None)

    _dispatch_fix(client, branch)

    assert timeouts == [None]
    prompt = stub_spawn.calls[0]["prompt"]
    assert prompt == _expected_fix_prompt(client, branch)


def _seed_origin_renamed_upstream(
    client: ClientConfig, local_branch: str, remote_branch: str
) -> None:
    """Like ``_seed_origin``, but the pushed branch and the local tracking
    branch have different names (#2145) -- reproducing a worktree whose
    checked-out branch was renamed locally after being pushed under another
    name.

    ``git branch <local_branch> --track origin/<remote_branch>`` is used
    instead of ``git checkout -b`` because ``git worktree add`` refuses a
    branch already checked out elsewhere (the main checkout stays on
    ``main``); a plain ``git branch --track`` only creates the ref and its
    upstream config without moving HEAD.
    """
    repo = client.workspace_path
    _seed_bare_origin_with_main(client)

    git_in(repo, "checkout", "-b", remote_branch)
    (repo / "shared.txt").write_text("branch side\n", encoding="utf-8")
    git_in(repo, "add", "shared.txt")
    git_in(repo, "commit", "-m", "impl commit")
    git_in(repo, "push", "origin", remote_branch)

    git_in(repo, "checkout", "main")
    git_in(repo, "branch", "-D", remote_branch)
    git_in(repo, "fetch", "origin")
    git_in(repo, "branch", local_branch, "--track", f"origin/{remote_branch}")


def test_dispatch_fix_agent_resolves_differently_named_upstream(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#2145: local branch name differs from the pushed remote branch name --
    dispatch_fix_agent resolves via the branch's configured upstream (@{u})
    instead of guessing origin/<local branch name>, which does not exist."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    local_branch = "dev/2145-local"
    remote_branch = "dev/2145-remote"
    _seed_origin_renamed_upstream(client, local_branch, remote_branch)
    _seed_fix_parent_session(client, "parent-session")

    session_id = dispatch_fix_agent(
        client=client,
        branch=local_branch,
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2145",
        ticket_id="2145",
        lane="default",
        parent="parent-session",
    )

    assert session_id == "spawned-session-id"
    assert len(stub_spawn.calls) == 1


def test_dispatch_fix_agent_ref_resolution_failure_names_upstream_in_message(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#2145: when neither the branch's upstream nor a guessed origin/<branch>
    resolves, the error names what was checked instead of leaking a raw
    rev-parse failure, and never invents a ref that isn't in the repo."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2145-never-pushed"
    repo = client.workspace_path
    _seed_bare_origin_with_main(client)
    # create_worktree starts a brand-new branch from origin/<default_branch>
    # (the only path reachable here, since neither a local nor a remote ref
    # for `branch` exists yet) and git's default branch.autoSetupMerge would
    # otherwise configure @{u} = origin/main for it -- that's a resolvable
    # upstream, just not the one this test needs absent. Disabling it
    # reproduces the genuine "nothing resolves" case: a brand-new branch
    # with no tracking config and no pushed history of its own.
    git_in(repo, "config", "branch.autoSetupMerge", "false")

    with pytest.raises(
        RemoteRefUnresolvedError, match="no upstream configured"
    ) as excinfo:
        dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2145",
            ticket_id="2145",
            lane="default",
            parent="parent-session",
        )

    assert f"origin/{branch}" in str(excinfo.value)
    assert stub_spawn.calls == []


def _seed_worktree_with_unpushed_commit(
    client: ClientConfig, branch: str, *, auto_setup_merge: bool = True
) -> Path:
    """Bare origin + a real worktree on *branch* carrying one commit of its own.

    Models the git state a cw dispatch worktree actually reaches (#2209): the
    impl agent commits directly on the session worktree's local branch, which
    carries the templated ``<prefix>/<ticket>`` name whatever name it was later
    pushed under. With *auto_setup_merge* False the branch gets no ``@{u}`` at
    all; left True, git's default configures ``@{u} = origin/main`` — a ref
    that resolves but whose tip is not this worktree's HEAD.
    """
    from cw.worktree import create_worktree

    repo = client.workspace_path
    _seed_bare_origin_with_main(client)
    if not auto_setup_merge:
        git_in(repo, "config", "branch.autoSetupMerge", "false")
    worktree = create_worktree(client, branch)
    (worktree / "impl.txt").write_text("impl work\n", encoding="utf-8")
    git_in(worktree, "add", "impl.txt")
    git_in(worktree, "commit", "-m", "impl commit")
    return worktree


def test_dispatch_fix_agent_uses_reported_remote_branch_when_no_upstream(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """#2209 regression: the impl pushed under a slug name and set no upstream.

    Nothing in the repo names ``origin/dev/2209``; only the sentinel-reported
    ``origin/dev/2209-short-description`` carries HEAD. The worktree stays keyed
    by the templated local branch, which is what every other pipeline stage
    provisions.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2209"
    worktree = _seed_worktree_with_unpushed_commit(
        client, branch, auto_setup_merge=False
    )
    git_in(worktree, "push", "origin", "HEAD:refs/heads/dev/2209-short-description")
    _seed_fix_parent_session(client, "parent-session")

    session_id = dispatch_fix_agent(
        client=client,
        branch=branch,
        remote_branch="dev/2209-short-description",
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2209",
        ticket_id="2209",
        lane="default",
        parent="parent-session",
    )

    assert session_id == "spawned-session-id"
    assert len(stub_spawn.calls) == 1
    assert stub_spawn.calls[0]["worktree"] == worktree_path_for(client, branch)


def test_dispatch_fix_agent_reported_branch_outranks_default_branch_upstream(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """The ticket's core repro: default ``autoSetupMerge`` + a reported branch.

    ``@{u}`` is ``origin/main`` here — it resolves, so the pre-#2209 tree picked
    it and then died on the post-hoc HEAD check, looping review -> failed
    dispatch -> review forever. Under the HEAD-matching ladder ``origin/main``
    simply fails the tip test and the reported branch wins.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2209"
    worktree = _seed_worktree_with_unpushed_commit(client, branch)
    git_in(worktree, "push", "origin", "HEAD:refs/heads/dev/2209-short-description")
    _seed_fix_parent_session(client, "parent-session")

    dispatch_fix_agent(
        client=client,
        branch=branch,
        remote_branch="dev/2209-short-description",
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2209",
        ticket_id="2209",
        lane="default",
        parent="parent-session",
    )

    assert len(stub_spawn.calls) == 1


def test_dispatch_fix_agent_stale_reported_branch_falls_through_to_templated_guess(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """An existing-but-stale reported ref is skipped, not raised on.

    ``origin/dev/2209-old-slug`` resolves, but its tip is the earlier commit A;
    HEAD has since advanced to B, which was pushed under the templated name.
    "First existing" was fatal here with no rescue from any later rung — the
    exact gap the tip-matching ladder closes.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2209"
    worktree = _seed_worktree_with_unpushed_commit(
        client, branch, auto_setup_merge=False
    )
    git_in(worktree, "push", "origin", "HEAD:refs/heads/dev/2209-old-slug")
    (worktree / "impl.txt").write_text("more impl work\n", encoding="utf-8")
    git_in(worktree, "add", "impl.txt")
    git_in(worktree, "commit", "-m", "second impl commit")
    git_in(worktree, "push", "origin", f"HEAD:refs/heads/{branch}")
    _seed_fix_parent_session(client, "parent-session")

    dispatch_fix_agent(
        client=client,
        branch=branch,
        remote_branch="dev/2209-old-slug",
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2209",
        ticket_id="2209",
        lane="default",
        parent="parent-session",
    )

    assert len(stub_spawn.calls) == 1


def test_dispatch_fix_agent_raises_when_every_candidate_exists_but_head_diverged(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """Existence alone is never sufficient, at any rung.

    Both candidates resolve, both sit at commit A, and HEAD has moved on to an
    unpushed commit B. Nothing describes the tree that would ship, so the
    dispatch refuses rather than merging onto a branch state no remote holds.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2209"
    worktree = _seed_worktree_with_unpushed_commit(
        client, branch, auto_setup_merge=False
    )
    git_in(worktree, "push", "origin", f"HEAD:refs/heads/{branch}")
    git_in(worktree, "push", "origin", "HEAD:refs/heads/dev/2209-old-slug")
    (worktree / "impl.txt").write_text("unpushed work\n", encoding="utf-8")
    git_in(worktree, "add", "impl.txt")
    git_in(worktree, "commit", "-m", "unpushed impl commit")
    _seed_fix_parent_session(client, "parent-session")

    with pytest.raises(RemoteRefUnresolvedError) as excinfo:
        dispatch_fix_agent(
            client=client,
            branch=branch,
            remote_branch="dev/2209-old-slug",
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2209",
            ticket_id="2209",
            lane="default",
            parent="parent-session",
        )

    assert "reported remote branch origin/dev/2209-old-slug does not resolve; " in str(
        excinfo.value
    )
    assert stub_spawn.calls == []


def test_dispatch_fix_agent_absent_reported_branch_falls_back_to_existing_ladder(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """A reported branch that was never pushed costs the #2145 upstream path nothing."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    local_branch = "dev/2145-local"
    remote_branch = "dev/2145-remote"
    _seed_origin_renamed_upstream(client, local_branch, remote_branch)
    _seed_fix_parent_session(client, "parent-session")

    dispatch_fix_agent(
        client=client,
        branch=local_branch,
        remote_branch="dev/never-pushed",
        prompt=_FIX_PROMPT_TEXT,
        label="fix-2145",
        ticket_id="2145",
        lane="default",
        parent="parent-session",
    )

    assert len(stub_spawn.calls) == 1


def test_dispatch_fix_agent_unresolvable_reported_and_templated_ref_raises(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """Nothing resolves at all: the message names every rung that was tried."""
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2209-never-pushed"
    _seed_bare_origin_with_main(client)
    git_in(client.workspace_path, "config", "branch.autoSetupMerge", "false")

    with pytest.raises(RemoteRefUnresolvedError) as excinfo:
        dispatch_fix_agent(
            client=client,
            branch=branch,
            remote_branch="dev/2209-also-never-pushed",
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2209",
            ticket_id="2209",
            lane="default",
            parent="parent-session",
        )

    message = str(excinfo.value)
    assert (
        "reported remote branch origin/dev/2209-also-never-pushed does not resolve; "
        in message
    )
    assert "no upstream configured" in message
    assert f"origin/{branch}" in message
    assert stub_spawn.calls == []


def test_dispatch_fix_agent_names_configured_upstream_when_ladder_exhausts(
    make_git_repo: Callable[..., Path],
    tmp_path: Path,
    stub_spawn: _SpawnRecorder,
) -> None:
    """The upstream-configured message variant: ``@{u}`` resolves but is stale.

    Default ``autoSetupMerge`` leaves ``@{u} = origin/main``; the branch itself
    was never pushed under any name. The error must name the upstream it
    actually consulted rather than claiming none was configured.
    """
    from cw.reconcile.review_recipes.fix_agent import dispatch_fix_agent

    client = _make_fix_client(make_git_repo, tmp_path)
    branch = "dev/2209-unpushed"
    _seed_worktree_with_unpushed_commit(client, branch)
    _seed_fix_parent_session(client, "parent-session")

    with pytest.raises(RemoteRefUnresolvedError) as excinfo:
        dispatch_fix_agent(
            client=client,
            branch=branch,
            prompt=_FIX_PROMPT_TEXT,
            label="fix-2209",
            ticket_id="2209",
            lane="default",
            parent="parent-session",
        )

    message = str(excinfo.value)
    assert "configured upstream is 'origin/main'" in message
    assert f"origin/{branch} does not resolve either" in message
    assert stub_spawn.calls == []
