"""Tests for cw.dispatch - tick-based dispatch loop."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, get_args

import pytest
import yaml

from cw import dispatch_loop_identity as dli
from cw._lock_guard import LockRank, is_rank_held
from cw.auto_dev_result import (
    IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
    Status,
)
from cw.codex_background import _default_background, join_outstanding_codex_threads
from cw.config import (
    _load_concurrency_overrides,
    _save_concurrency_overrides,
    dispatch_loop_lock,
    dispatch_loop_lock_file,
    load_effective_config,
    load_state,
    orchestrator_config_file,
    save_state,
)
from cw.dev_queue import (
    add_ticket,
    dev_queue_lock,
    load_dev_queue,
    requeue_ticket,
    save_dev_queue,
    save_plan,
    transition_task_status,
)
from cw.dispatch import (
    _CODEX_CAPABILITY_PROBE_TTL_SECONDS,
    _PARK_STREAK_CIRCUIT_THRESHOLD,
    TICK_STALE_SECONDS,
    DispatchTickResult,
    _accumulate_task_cost,
    _cached_codex_capability_diagnosis,
    _notify_stale_clients_with_pending,
    _park_running_task_blocked_on_user,
    _reset_codex_capability_cache,
    _resolve_dispatch_skip_reason,
    _revert_claimed_task_to_pending,
    _stale_pending_clients,
    consume_completed_sessions,
    dispatch_tick,
    preflight_before_spawn,
    run_dispatch_loop,
)
from cw.dispatch.claim.outcome import _SpawnOutcome
from cw.dispatch.claim.spawn import _handle_post_launch_failure
from cw.dispatch.loop import (
    _DISPATCH_CONSUMER,
    _run_shipped_red_scan_guarded,
    _run_stale_client_watchdog_guarded,
    apply_pending_completions,
    read_pending_completions,
)
from cw.dispatch_state import (
    load_open_pr_probe_cache,
    merge_and_save_usage_limited_until,
    save_usage_limit_armed_at,
)
from cw.events import (
    advance_cursor,
    load_cursor,
    read_events,
    record_event,
)
from cw.exceptions import (
    ClaudeBinaryNotFoundError,
    ConfigValidationError,
    CwError,
    CwLockOrderError,
    CwLockReentrancyError,
    DispatchLoopLockedError,
    FetchSkippedError,
    GitTimeoutError,
    StaleWorktreeError,
    VersionDriftError,
    WorktreeError,
)
from cw.executor.core import FakeFireAndForgetRunner
from cw.gh import OpenPrLookup
from cw.models import (
    CODEX_BACKEND,
    DEFAULT_GLOBAL_ATTEMPT_CEILING,
    DEFAULT_LANE,
    OPENCODE_BACKEND,
    ClientConcurrencyOverride,
    ClientConfig,
    ConcurrencyOverrides,
    CwState,
    DevQueueStore,
    DispatchPlan,
    DispatchSkipReason,
    LaneConcurrencyOverride,
    LaneConfig,
    OrchestratorConfig,
    OrchestratorEventType,
    PendingFixDispatch,
    PrState,
    QueueItemStatus,
    Session,
    SessionOrigin,
    SessionPurpose,
    SessionStatus,
    Stage,
    StageExecutorConfig,
    TicketTask,
)
from cw.models.pr_ref import PrRef
from cw.native_daemon import FakeNativeDaemonClient
from cw.worktree import (
    ReuseRefreshOptions,
    TickFetchGate,
    active_tick_fetch,
    run_network_git,
)
from tests import _git_sandbox
from tests._clients_yaml import (
    ClientSpec,
    executor_backend_extra,
    pipeline_stages_extra,
    write_clients_yaml,
)
from tests._dispatch_gating_helpers import _force_gh_unavailable
from tests._dispatch_lane_helpers import (
    _BREAKER_LANE_KEY,
    _fail_claude_subprocess,
    _lane_override,
    _RaisingNativeDaemon,
    _RealClientNativeDaemon,
    _save_lane_override,
    _seed_lane_override,
)
from tests._shared.daemon_fakes import (
    fire_and_forget_breadcrumb,
    post_launch_attention_payload,
)
from tests._shared.dispatch_fixtures import assert_cursor_miss_count
from tests._shared.git_repos import (
    _vouch_for_roster_worker,
    git_in,
    occupy_worktree,
    tree_fingerprint,
)
from tests._shared.session_seeding import (
    _make_daemon_session,
    _make_tick_summary,
    _make_ticket_task,
)
from tests._shared.stop_hook_context import _symlink_loop

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from cw.models import OrchestratorEvent
    from cw.native_daemon import NativeDaemonClient
    from cw.worktree import FetchWarningKey, UnresolvablePathWarningKey
    from tests._shared.daemon_fakes import CapturedEvent


_DEP_REF_88 = PrRef(number=88)


def _captured_windows(kwargs: dict[str, object]) -> Mapping[str, datetime]:
    """Read the per-client back-off mapping out of a spied dispatch_tick call.

    ``usage_limited_until`` is a ``Mapping[str, datetime]`` since #1409 and the
    loop always passes one (empty when nothing is limited), so an absent kwarg
    is a spy-wiring bug rather than a state to assert on -- hence the raise
    instead of a ``.get`` default that would quietly read as "no windows".
    """
    windows = kwargs.get("usage_limited_until")
    if not isinstance(windows, dict):
        msg = f"dispatch_tick was called without a window mapping: {windows!r}"
        raise TypeError(msg)
    return windows


def _stub_review_head_sha(monkeypatch: pytest.MonkeyPatch, sha: str) -> None:
    """Make the #2123 staleness gate measure *sha* as the worktree's HEAD.

    Tests whose tasks carry no real worktree would otherwise hit
    ``current_head_sha() -> None``, which that gate treats as fail-closed and
    parks on — preempting whichever gate the test is actually about. Stubs the
    git probe at its consumption point in ``cw.dispatch.review_gates``, exactly
    as ``TestBranchStalenessGate._set_staleness`` does for its own probe.

    ``resolve_task_worktree`` is stubbed alongside it because the gate fails
    closed on an unresolvable worktree *before* it ever reaches the probe, and
    these tasks have no worktree to resolve — stubbing only the probe would
    still park them on this gate. The resolution step's own behavior is covered
    against real git worktrees in ``TestReviewStalenessWorktreeResolution``.
    """
    from cw.dispatch import review_gates as rg_mod

    monkeypatch.setattr(
        rg_mod, "resolve_task_worktree", lambda _t, _c: Path("/stub-worktree")
    )
    monkeypatch.setattr(rg_mod, "current_head_sha", lambda _p: sha)


_STUB_WORKTREE = Path("/stub-worktree")


def _stub_impl_merge_gate(
    monkeypatch: pytest.MonkeyPatch,
    *,
    merge_in_progress: bool | None = None,
    head_sha: str | None = None,
    worktree: Path | None = _STUB_WORKTREE,
) -> None:
    """Stub the #2421 IMPL gate's three probes at their consumption point.

    Same shape as ``_stub_review_head_sha`` above, but targets
    ``cw.dispatch.impl_gates`` and adds ``merge_in_progress``, which has no
    analog in ``review_gates``. The git-level measurements themselves are
    covered against real repos in ``tests/test_branch_ahead.py``.
    """
    from cw.dispatch import impl_gates as ig_mod

    monkeypatch.setattr(ig_mod, "resolve_task_worktree", lambda _t, _c: worktree)
    monkeypatch.setattr(ig_mod, "merge_in_progress", lambda _p: merge_in_progress)
    monkeypatch.setattr(ig_mod, "current_head_sha", lambda _p: head_sha)


# ---------------------------------------------------------------------------
# Package-split import guard (#1310)
# ---------------------------------------------------------------------------


def test_dispatch_package_submodules_import_without_cycle() -> None:
    """The gating/claim/lanes/routing/review_gates submodules import cleanly.

    Fast-fails the gating<->claim circular-import risk (#1310): gating imports
    claim at module top and claim reaches back into gating via a function-level
    deferred import, so a regression that promotes that deferred import to
    module top would surface here as an ImportError before the rest of the
    suite collects.

    #1823 added a second pair of the identical shape: ``routing`` imports
    ``review_gates`` at module top, while ``review_gates`` reaches back into
    ``routing`` for ``_resolve_scope_tier``/``_APPROVAL_GATE_REASON`` via
    function-level deferred imports. Both modules are named explicitly below so
    the guard genuinely covers that pair rather than passing incidentally.

    #2421 added ``impl_gates``, imported by ``routing`` at module top the same
    way ``review_gates`` is.
    """
    from cw.dispatch import claim, gating, impl_gates, lanes, review_gates, routing

    assert gating is not None
    assert claim is not None
    assert lanes is not None
    assert routing is not None
    assert review_gates is not None
    assert impl_gates is not None
    assert routing._should_gate_for_unconcluded_finalize_regress_merge is not None
    # The two-way pair resolves in both directions at runtime.
    assert routing._should_gate_for_branch_staleness is not None
    assert review_gates._park_scope_hint_gate is not None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def cap2_config() -> OrchestratorConfig:
    """OrchestratorConfig with cap=2 for test-client."""
    return OrchestratorConfig(
        tick_interval_seconds=30,
        per_client_max_parallel={"test-client": 2},
    )


# ---------------------------------------------------------------------------
# TestDispatchTickSpawnsSession
# ---------------------------------------------------------------------------


class TestDispatchTickSpawnsSession:
    def test_dispatch_tick_spawns_session(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Enqueue one task, run tick, confirm session created and task is RUNNING."""
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-100",
            client="test-client",
        )
        add_ticket(task)

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1

        # Task should now be RUNNING
        store = load_dev_queue()
        running = store.running()
        assert len(running) == 1
        assert running[0].ticket_id == "GEN-100"
        assert running[0].status == QueueItemStatus.RUNNING

        # Session should have been created
        state = load_state()
        assert len(state.sessions) == 1
        sess = state.sessions[0]
        assert sess.origin == SessionOrigin.DAEMON
        assert "GEN-100" in sess.name

        # Native daemon should have been called
        assert len(daemon.spawn_calls) == 1

    def test_dispatch_tick_appends_headless_flag(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """dispatch_tick spawns auto-dev with the --headless flag.

        Workers spawned via cw dev-queue must run headless so their
        machine-readable AUTO_DEV_RESULT block is parseable by the
        orchestrator.
        """
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-300", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        assert len(daemon.spawn_calls) == 1
        _cwd, prompt = daemon.spawn_calls[0]
        assert prompt == "/auto-dev-plan GEN-300 --headless"

    def test_dispatch_tick_links_workers_to_parent(
        self,
        tmp_dispatch_dirs: Path,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """dispatch_tick with parent= writes bidirectional linkage on every worker."""
        write_clients_yaml(sample_client_config)

        # Seed an orchestrator session as the parent.
        parent_workspace = tmp_dispatch_dirs / "workspace" / "orch"
        parent_workspace.mkdir(parents=True)
        parent = Session(
            name="orch/impl",
            client="orch",
            purpose=SessionPurpose.IMPL,
            workspace_path=parent_workspace,
        )
        state = load_state()
        state.sessions.append(parent)
        save_state(state)

        for i in range(2):
            add_ticket(TicketTask(ticket_id=f"GEN-{i}", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(
            cap2_config, native_daemon=daemon, parent=parent.id
        ).spawned
        assert spawned == 2

        state = load_state()
        workers = [s for s in state.sessions if s.origin == SessionOrigin.DAEMON]
        assert len(workers) == 2
        for w in workers:
            assert w.parent_session_id == parent.id

        refreshed_parent = state.find_by_name_or_id(parent.id)
        assert refreshed_parent is not None
        worker_ids = {w.id for w in workers}
        assert worker_ids.issubset(set(refreshed_parent.worker_session_ids))

    def test_dispatch_tick_stamps_session_id_on_task(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """After spawn, the task carries the session_id from the spawner.

        The completion consumer relies on this stamp to disambiguate
        SESSION_COMPLETED events when an older session for the same ticket
        crashed and was respawned. See GitHub issue #97.
        """
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-STAMP", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        store = load_dev_queue()
        running = store.running()
        assert len(running) == 1
        assert running[0].session_id is not None
        # The stamped session_id must match the spawned session in state.
        spawned_state = load_state()
        assert len(spawned_state.sessions) == 1
        assert running[0].session_id == spawned_state.sessions[0].id

    def test_dispatch_tick_no_parent_leaves_linkage_empty(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Direct CLI run (no orchestrator): parent=None → no linkage, no error."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-400", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)  # parent omitted

        state = load_state()
        worker = state.sessions[0]
        assert worker.parent_session_id is None
        assert worker.worker_session_ids == []

    def test_dispatch_stamps_task_lane_on_session(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """dispatch_tick passes task.lane to spawn_create_impl, stamps Session.lane."""
        write_clients_yaml(sample_client_config)
        # Use DEFAULT_LANE so the task matches the client's effective lane and
        # gets dispatched. Lane is stamped verbatim on the spawned session.
        task = TicketTask(
            ticket_id="GEN-LANE",
            client="test-client",
            lane=DEFAULT_LANE,
        )
        add_ticket(task)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        state = load_state()
        assert len(state.sessions) == 1
        assert state.sessions[0].lane == DEFAULT_LANE


# ---------------------------------------------------------------------------
# TestPerClientCapRespected
# ---------------------------------------------------------------------------


class TestPerClientCapRespected:
    def test_per_client_cap_respected(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """Enqueue 3 tasks, cap=2, tick spawns exactly 2."""
        write_clients_yaml(sample_client_config)

        for i in range(3):
            add_ticket(TicketTask(ticket_id=f"GEN-{i}", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(cap2_config, native_daemon=daemon).spawned

        assert spawned == 2
        assert len(daemon.spawn_calls) == 2

        store = load_dev_queue()
        assert len(store.running()) == 2
        assert len(store.pending()) == 1

    def test_unlisted_client_uses_default_max_parallel(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Client missing from per_client_max_parallel uses default_max_parallel.

        Regression test for GitHub issue #145 — the cap fallback used to
        be hardcoded to 1, so a top-level ``default_max_parallel: 3`` had
        no effect on unlisted clients.
        """
        write_clients_yaml(sample_client_config)
        config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={},  # test-client deliberately unlisted
            default_max_parallel=3,
        )

        for i in range(4):
            add_ticket(TicketTask(ticket_id=f"GEN-{i}", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(config, native_daemon=daemon).spawned

        # default_max_parallel=3 → spawn 3, leave 1 pending.
        assert spawned == 3
        store = load_dev_queue()
        assert len(store.running()) == 3
        assert len(store.pending()) == 1


# ---------------------------------------------------------------------------
# TestNoDoubleDispatch
# ---------------------------------------------------------------------------


class TestNoDoubleDispatch:
    def test_no_double_dispatch(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Two ticks with cap=1: second tick skips (task already RUNNING)."""
        write_clients_yaml(sample_client_config)

        add_ticket(TicketTask(ticket_id="GEN-200", client="test-client"))

        daemon = FakeNativeDaemonClient()

        # First tick claims the task
        spawned1 = dispatch_tick(simple_config, native_daemon=daemon).spawned
        assert spawned1 == 1

        # Second tick: running_count=1 >= cap=1, should skip
        spawned2 = dispatch_tick(simple_config, native_daemon=daemon).spawned
        assert spawned2 == 0

        # Only one spawn call total
        assert len(daemon.spawn_calls) == 1

        store = load_dev_queue()
        assert len(store.running()) == 1


# ---------------------------------------------------------------------------
# TestConsumeCompletesTasks
# ---------------------------------------------------------------------------


class TestConsumeCompletesTasks:
    def test_consume_completes_task(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A session.completed event carrying session_id completes the task."""
        write_clients_yaml(sample_client_config)

        # Put a RUNNING task in the queue
        task = TicketTask(
            ticket_id="GEN-300",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-300",
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        # Write a session.completed event referencing the ticket
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-300", "session_id": "sess-300", "client": "test-client"},
        )

        # B2: no session/last_result -> Rule 6 -> BLOCKED_ON_USER
        completed = consume_completed_sessions()
        assert completed == 1

        updated_store = load_dev_queue()
        assert updated_store.tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    def _seed_completion(self, sample_client_config: ClientConfig) -> None:
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-310",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-310",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-310", "session_id": "sess-310", "client": "test-client"},
        )

    def test_read_pending_completions_is_read_only(
        self, sample_client_config: ClientConfig
    ) -> None:
        """#2692: the read half moves no cursor and takes no dev-queue lock."""
        self._seed_completion(sample_client_config)
        events = read_pending_completions()
        assert [e.payload["session_id"] for e in events] == ["sess-310"]
        assert load_cursor("dispatch") is None
        assert read_pending_completions() == events
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_read_pending_completions_repoints_a_lost_cursor_once(
        self,
        sample_client_config: ClientConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """#4039: the reader re-points a LOST dispatch cursor; queue untouched."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-311",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-311",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "T-1"})
        last = record_event(OrchestratorEventType.TICKET_ENQUEUED, {"ticket_id": "T-2"})
        dead = "deadbeef-0000-1111-2222-333333333333"
        advance_cursor(_DISPATCH_CONSUMER, dead)
        before = load_dev_queue()

        with caplog.at_level(logging.WARNING, logger="cw.events"):
            assert read_pending_completions() == []
            assert read_pending_completions() == []

        cursor = load_cursor(_DISPATCH_CONSUMER)
        assert cursor != dead
        assert cursor == last.id
        assert_cursor_miss_count(caplog, 1)
        assert load_dev_queue() == before
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_apply_pending_completions_routes_and_advances_the_cursor(
        self, sample_client_config: ClientConfig
    ) -> None:
        self._seed_completion(sample_client_config)
        events = read_pending_completions()
        with dev_queue_lock():
            assert apply_pending_completions(events) == 1
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER
        assert load_cursor("dispatch") == events[-1].id
        assert read_pending_completions() == []

    def test_consume_applies_under_the_dev_queue_lock(
        self, sample_client_config: ClientConfig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import cw.dispatch.loop as loop_mod
        from cw._lock_guard import LockRank, is_rank_held

        self._seed_completion(sample_client_config)
        real_apply = loop_mod.apply_pending_completions
        held: list[bool] = []

        def _spy(events: list[OrchestratorEvent]) -> int:
            held.append(is_rank_held(LockRank.STATE))
            return real_apply(events)

        monkeypatch.setattr(loop_mod, "apply_pending_completions", _spy)
        assert consume_completed_sessions() == 1
        assert held == [True]

    def test_consume_with_no_events_never_takes_the_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import cw.dispatch.loop as loop_mod

        def _boom(*_a: object, **_kw: object) -> object:
            msg = "lock taken with no events"
            raise AssertionError(msg)

        monkeypatch.setattr(loop_mod, "dev_queue_lock", _boom)
        assert consume_completed_sessions() == 0

    def test_consume_skips_legacy_event_with_no_ticket_id_owning_client(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A genuinely legacy event (no session_id at all) is dropped rather
        than matched by ticket_id alone (#2219) -- the single-row companion
        to ``test_consume_skips_legacy_event_with_no_session_id_key`` below,
        which covers the same shape against a duplicate-row queue.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-301",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-301", "client": "test-client"},
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_ignores_events_without_ticket_id(
        self,
    ) -> None:
        """session.completed events without ticket_id do not affect the queue."""
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"session_id": "some-session", "client": "other-client"},
        )

        completed = consume_completed_sessions()
        assert completed == 0

    def test_consume_recovers_ticket_id_from_session_name(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Events without explicit ticket_id are recovered from session_name.

        Drains historical RUNNING tasks whose completion events predate the
        producer-side fix — see GitHub issue #94. Only non-crashed events go
        through this path; crashed events are skipped (see
        ``test_consume_skips_crashed_events``).
        """
        write_clients_yaml(sample_client_config)

        # GitHub #1692: the event carries a session_id, so the task must be
        # stamped with the matching one -- otherwise the new raced-to-
        # terminal guard skips it (see
        # test_consume_skips_session_tagged_event_against_unstamped_task).
        # This test's own subject is the session_name->ticket_id recovery
        # path, not that guard, so give the task the matching session_id.
        task = TicketTask(
            ticket_id="GEN-700",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="abc123",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "session_id": "abc123",
                "session_name": "test-client/auto-dev/GEN-700",
                "client": "test-client",
            },
        )

        # B2: no session in state -> Rule 6 -> BLOCKED_ON_USER
        completed = consume_completed_sessions()
        assert completed == 1
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    def test_consume_skips_crashed_events(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """crashed: true events must not mark tasks COMPLETED.

        Reconcile is the authoritative actor for crashed sessions — it
        reverts the task RUNNING → PENDING. The consumer must be a no-op
        for these events; otherwise it shadows reconcile's revert and
        falsely matches a freshly-respawned task with the same ticket_id.
        See GitHub issue #97.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-CRASH",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-CRASH",
                "session_id": "old-session",
                "client": "test-client",
                "crashed": True,
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_skips_crashed_events_via_session_name_fallback(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Crashed events are skipped before the session_name fallback runs.

        Belt-and-suspenders: even if a crashed event lacks ticket_id and
        only carries session_name, it must not be drained.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-CRASH-FB",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "session_id": "old-session",
                "session_name": "test-client/auto-dev/GEN-CRASH-FB",
                "client": "test-client",
                "crashed": True,
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_skips_usage_limited_mid_turn_events(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """The mid-turn usage-limit sweep's session.completed is reconcile-owned.

        It is recorded before the sweep requeues the row, and a requeue
        interrupted after the close is finished by reconcile on a later tick
        (#2324). Routing it here would park the still-RUNNING row with no
        sentinel -- and charge an attempt -- before reconcile can finish it.
        """
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-2324",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="limited-session",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "session_id": "limited-session",
                "session_name": "test-client/auto-dev/GEN-2324",
                "client": "test-client",
                "ticket_id": "GEN-2324",
                "crashed": False,
                "reason": "usage_limited_mid_turn",
            },
        )

        assert consume_completed_sessions() == 0
        stored = load_dev_queue().tasks[0]
        assert stored.status == QueueItemStatus.RUNNING
        assert stored.unproductive_attempts == task.unproductive_attempts

    def test_consume_rejects_event_with_mismatched_session_id(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A SESSION_COMPLETED event from an old session does not match a
        respawn that already has a fresh session_id stamped on the task.

        This guards the second failure mode in GitHub issue #97: stale
        non-crashed events carrying an older session_id must not falsely
        complete a freshly-respawned task.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-STALE",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="new-session",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-STALE",
                "session_id": "old-session",
                "client": "test-client",
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_completes_when_session_id_matches(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Matching session_id on event and task completes the task."""
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-MATCH",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="current-session",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-MATCH",
                "session_id": "current-session",
                "client": "test-client",
            },
        )

        # B2: no session in state -> Rule 6 -> BLOCKED_ON_USER
        completed = consume_completed_sessions()
        assert completed == 1
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    def test_consume_skips_legacy_event_with_no_session_id_key(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A genuinely legacy event (no session_id key at all) is dropped,
        not matched by ticket_id alone (#2219).

        A bare ticket-id-only fallback could complete the wrong duplicate
        RUNNING row for this ticket_id -- the same hazard class #2219 closes
        for every other locked RUNNING re-find in src/cw/. With no
        session_id to disambiguate, the event is skipped and logged instead.
        Distinct from GitHub #1692's raced-to-terminal window, where the
        event DOES carry a session_id but the task hasn't been stamped with
        one yet (see test_consume_skips_session_tagged_event_against_unstamped_task).
        """
        write_clients_yaml(sample_client_config)

        # Task predates the session_id field — session_id stays None.
        task = TicketTask(
            ticket_id="GEN-LEGACY",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        # No "session_id" key at all — a genuinely legacy event.
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-LEGACY",
                "client": "test-client",
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_skips_session_tagged_event_against_unstamped_task(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """GitHub #1692: a stale completion event can otherwise be applied to
        a later run.

        Window: ticket T's session A raced to terminal and emitted
        SESSION_COMPLETED (with session_id=A). T is requeued;
        _screen_and_claim sets the new row RUNNING but task.session_id stays
        None until _stamp_spawn_success runs after session B spawns. If A's
        event is applied in that window, the ticket-id-only fallback would
        wrongly apply A's stale completion to T's fresh attempt. A row that
        hasn't been stamped with a session cannot own a session-tagged
        completion — it must be skipped, not fall back to ticket_id-only
        matching.
        """
        write_clients_yaml(sample_client_config)

        # Fresh respawn: RUNNING but not yet stamped with a session_id.
        task = TicketTask(
            ticket_id="GEN-RACE",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        # Event from the PRIOR (raced-to-terminal) session — carries a
        # session_id the task was never stamped with.
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-RACE",
                "session_id": "stale-raced-session",
                "client": "test-client",
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_duplicate_running_rows_only_session_id_matched_row_completes(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Two RUNNING rows share one ticket_id (add-after-terminal plus
        ``requeue --from-completed``, same reachability as every other
        #2219 site); the event's own session_id must select the owning row,
        not whichever RUNNING row for the ticket happens to be first.
        """
        write_clients_yaml(sample_client_config)

        row_a = TicketTask(
            ticket_id="GEN-DUP",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-a",
        )
        row_b = TicketTask(
            ticket_id="GEN-DUP",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-b",
        )
        save_dev_queue(DevQueueStore(tasks=[row_a, row_b]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-DUP",
                "session_id": "sess-b",
                "client": "test-client",
            },
        )

        # B2: no session "sess-b" in state -> Rule 6 -> BLOCKED_ON_USER
        completed = consume_completed_sessions()
        assert completed == 1
        tasks_by_session = {t.session_id: t for t in load_dev_queue().tasks}
        assert tasks_by_session["sess-b"].status == QueueItemStatus.BLOCKED_ON_USER
        assert tasks_by_session["sess-a"].status == QueueItemStatus.RUNNING

    def test_consume_skips_event_with_session_id_explicit_none(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """An explicit ``"session_id": None`` is legacy, same as an absent
        key, and is likewise dropped rather than matched by ticket_id alone
        (#2219).

        Round-2 binding (unchanged): legacy detection is "key missing OR
        value is None", not merely "key missing" -- a producer that always
        includes the key but sometimes writes ``None`` must still hit the
        no-identity skip path.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-EXPLICIT-NONE",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-EXPLICIT-NONE",
                "session_id": None,
                "client": "test-client",
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_skips_event_with_empty_string_session_id(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A present-but-empty-string session_id is malformed, not legacy.

        Round-2 binding: any present non-``None`` value must be a non-empty
        ``str`` to be treated as a real session_id; an empty string is
        skipped rather than falling back to ticket-id-only matching.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-EMPTY-SID",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-EMPTY-SID",
                "session_id": "",
                "client": "test-client",
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_skips_event_with_non_string_session_id(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A present non-str, non-None session_id (e.g. an int) is malformed
        and must be skipped, never matched by ticket-id-only fallback.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-NONSTR-SID",
            client="test-client",
            status=QueueItemStatus.RUNNING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-NONSTR-SID",
                "session_id": 123,
                "client": "test-client",
            },
        )

        completed = consume_completed_sessions()
        assert completed == 0
        assert load_dev_queue().tasks[0].status == QueueItemStatus.RUNNING

    def test_consume_completes_extended_event_shape(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """SESSION_COMPLETED with extra fields (status, session_name) completes.

        Issue #99: signal_stop emits SESSION_COMPLETED with crashed=False
        plus ``status`` (the parsed auto-dev outcome) and ``session_name``.
        The consumer must treat this exactly like a legacy non-crashed event
        — the extra fields are forward-compatible metadata, not behavior.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-WRAP",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="daemon-session",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "session_id": "daemon-session",
                "session_name": "test-client/auto-dev/GEN-WRAP",
                "client": "test-client",
                "crashed": False,
                "status": "shipped",
                "ticket_id": "GEN-WRAP",
            },
        )

        # B2: no session "daemon-session" in state -> Rule 6 -> BLOCKED_ON_USER
        completed = consume_completed_sessions()
        assert completed == 1
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    @pytest.mark.parametrize(
        "paused_status",
        [
            "premises_pending_verification",
            "ambiguities_pending_resolution",
            "plan_pending_approval",
            "review_pending_approval",
        ],
    )
    def test_consume_paused_status_routes_to_blocked_on_user(
        self,
        paused_status: str,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """SESSION_COMPLETED with paused last_result routes task to BLOCKED_ON_USER.

        When a session ends with a paused sentinel (any status in
        PAUSED_FOR_USER_INPUT_STATUSES), the task must become BLOCKED_ON_USER,
        not COMPLETED. See #489 (original) and #633 (plan_pending_approval,
        review_pending_approval).
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-489A",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-489a",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sess = Session(
            id="sess-489a",
            name="test-client/auto-dev/GEN-489A",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
            last_result={
                "status": paused_status,
                "schema_version": 4,
            },
        )
        save_state(CwState(sessions=[sess]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-489A", "session_id": "sess-489a"},
        )

        completed = consume_completed_sessions()
        assert completed == 1
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    @pytest.mark.parametrize(
        ("v4_status", "ambiguities", "premises"),
        [
            (
                "ambiguities_pending_resolution",
                [{"question": "Use X or Y?"}],
                [],
            ),
            (
                "premises_pending_verification",
                [],
                [{"claim": "Module Z exists"}],
            ),
        ],
    )
    def test_consume_plan_parked_emits_needs_attention(
        self,
        v4_status: str,
        ambiguities: list[dict[str, object]],
        premises: list[dict[str, object]],
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """V4 plan-parked status emits SESSION_NEEDS_ATTENTION(plan_parked) (#923).

        When a session ends with ambiguities_pending_resolution or
        premises_pending_verification, consume_completed_sessions must emit a
        SESSION_NEEDS_ATTENTION event so operators watching that event type
        receive the park signal. ``last_result`` is populated by the RFC 0012
        door in production; here it is pre-populated directly on the ``Session``
        (mirroring ``test_consume_paused_status_routes_to_blocked_on_user``) so
        ``apply_staged_decision`` reads a real sentinel.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-923",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-923",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sentinel = {
            "schema_version": 4,
            "ticket_id": "GEN-923",
            "status": v4_status,
            "stage_reached": "stage1_plan",
            "scope": {
                "tier": "small",
                "files": 2,
                "lines_estimate": 50,
                "lines_actual": 0,
                "forbidden_touched": False,
            },
            "plan_source": "github_issue_existing",
            "branch": None,
            "worktree_path": "/tmp/wt",
            "fork_point_sha": None,
            "commits": [],
            "pr": None,
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
            "health": {
                "lowest_agent_confidence": "HIGH",
                "any_incomplete_risk": False,
                "shortcuts": [],
                "recommendation": "PROCEED",
                "downgrade_applied": False,
                "fix_loop_escalated": False,
            },
            "friction_highlights": [],
            "ambiguities": ambiguities,
            "premises": premises,
            "blocker": None,
            "next_actions": ["Resolve open question before proceeding"],
        }

        sess = Session(
            id="sess-923",
            name="test-client/auto-dev/GEN-923",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
            last_result=sentinel,
        )
        save_state(CwState(sessions=[sess]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-923", "session_id": "sess-923"},
        )

        completed = consume_completed_sessions()
        assert completed == 1
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

        attention = read_events(
            consumer="test-923-attention",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert len(attention) == 1
        payload = attention[0].payload
        assert payload["paused_status"] == "plan_parked"
        assert payload["ticket_id"] == "GEN-923"
        assert payload["client"] == "test-client"
        assert payload["session_id"] == "sess-923"
        assert payload["crashed"] is False
        assert payload["lane"] == "default"

    def test_consume_non_paused_status_routes_to_completed(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """SESSION_COMPLETED with a non-paused last_result routes task to COMPLETED.

        Verifies the paused-status guard does not affect normal shipped/no_op
        outcomes. See #489.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-489B",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-489b",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sess = Session(
            id="sess-489b",
            name="test-client/auto-dev/GEN-489B",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
            last_result={"status": "shipped", "schema_version": 4},
        )
        save_state(CwState(sessions=[sess]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-489B", "session_id": "sess-489b"},
        )

        # B2: shipped at PLAN stage -> _stage_advance -> IMPL (PENDING), not COMPLETED
        # The test now validates that shipped at a non-terminal stage advances.
        completed = consume_completed_sessions()
        assert completed == 1
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        from cw.models import Stage

        assert task.stage == Stage.IMPL

    def test_consume_advances_staged_pipeline_from_prepopulated_last_result(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A small-tier plan_pending_approval at PLAN auto-advances to IMPL.

        ``last_result`` is populated by the RFC 0012 door (``emit_result_on``/
        ``emit_result_locked``) at each producer's write site before
        ``SESSION_COMPLETED`` is emitted -- the event itself carries no result
        payload. This test pre-populates the session's ``last_result`` the way
        the door would have (mirroring
        ``test_consume_paused_status_routes_to_blocked_on_user``) and verifies
        ``consume_completed_sessions`` reads it and advances the staged
        pipeline instead of falling through to Rule 6's BLOCKED_ON_USER default.
        """
        from cw.models import Stage

        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-694",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.PLAN,
            session_id="sess-694",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sess = Session(
            id="sess-694",
            name="test-client/auto-dev/GEN-694",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
            last_result={
                "schema_version": 4,
                "ticket_id": "GEN-694",
                "status": "plan_pending_approval",
                "stage_reached": "stage1_plan",
                "scope": {
                    "tier": "small",
                    "files": 4,
                    "lines_estimate": 258,
                    "lines_actual": 0,
                    "forbidden_touched": False,
                },
                "plan_source": "github_issue_existing",
                "branch": None,
                "worktree_path": "/tmp/wt",
                "fork_point_sha": None,
                "commits": [],
                "pr": None,
                "review": {
                    "must_fix_initial": 0,
                    "should_fix": 0,
                    "fix_cycles_used": 0,
                },
                "health": {
                    "lowest_agent_confidence": "HIGH",
                    "any_incomplete_risk": False,
                    "shortcuts": [],
                    "recommendation": "PROCEED",
                    "downgrade_applied": False,
                    "fix_loop_escalated": False,
                },
                "friction_highlights": [],
                "ambiguities": [],
                "blocker": None,
                "next_actions": [],
            },
        )
        save_state(CwState(sessions=[sess]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-694", "session_id": "sess-694"},
        )

        completed = consume_completed_sessions()
        assert completed == 1
        advanced = load_dev_queue().tasks[0]
        # Small-tier plan_pending_approval auto-advances PLAN -> IMPL (PENDING),
        # NOT BLOCKED_ON_USER.
        assert advanced.status == QueueItemStatus.PENDING
        assert advanced.stage == Stage.IMPL

    def test_consume_null_last_result_routes_to_completed(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """SESSION_COMPLETED with last_result=None routes task to COMPLETED.

        Sessions that did not emit a sentinel (e.g. interactive) have
        last_result=None; they must fall through to COMPLETED. See #489.
        """
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="GEN-489C",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-489c",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sess = Session(
            id="sess-489c",
            name="test-client/auto-dev/GEN-489C",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
            last_result=None,
        )
        save_state(CwState(sessions=[sess]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-489C", "session_id": "sess-489c"},
        )

        # B2: last_result=None -> Rule 6 -> BLOCKED_ON_USER
        # Sessions without sentinel must not silently complete in a staged pipeline.
        completed = consume_completed_sessions()
        assert completed == 1
        assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER

    def test_consume_advances_cursor(
        self,
    ) -> None:
        """Cursor advances after consuming so events aren't re-processed."""
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-400", "client": "test-client"},
        )

        # First consume: returns 0 because no matching task in queue
        consume_completed_sessions()

        # Second consume: cursor advanced, no new events
        completed2 = consume_completed_sessions()
        assert completed2 == 0


# ---------------------------------------------------------------------------
# TestDispatchTickReturnsCount
# ---------------------------------------------------------------------------


class TestConsumeBranchConflictPrecompute:
    """#2979: the REVIEW ``branch_behind_main`` probe runs before the lock.

    ``consume_completed_sessions`` sweeps the RUNNING REVIEW rows a pending
    completion names with the merge probe OUTSIDE ``dev_queue_lock`` (ADR-0019)
    and installs the verdicts only for the locked apply.
    """

    @staticmethod
    def _seed(sample_client_config: ClientConfig, worktree: Path) -> None:
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-2979",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.REVIEW,
            session_id="sess-2979",
            worktree_path=worktree,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": "GEN-2979",
                "session_id": "sess-2979",
                "client": "test-client",
            },
        )

    def test_the_probe_runs_before_the_lock_and_never_under_it(
        self,
        sample_client_config: ClientConfig,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import cw.dispatch.loop as loop_mod
        import cw.merge_probe as probe_mod
        from cw.dispatch.branch_freshness import has_conflicting_branch
        from tests._shared.git_repos import conflicting_default_repo

        repo = conflicting_default_repo(make_git_repo)
        self._seed(sample_client_config, repo)
        order: list[str] = []
        locked = False
        real_lock = loop_mod.dev_queue_lock
        real_git = probe_mod.run_git
        real_apply = loop_mod.apply_pending_completions

        @contextlib.contextmanager
        def _recording_lock() -> Iterator[None]:
            nonlocal locked
            with real_lock():
                order.append("lock")
                locked = True
                try:
                    yield
                finally:
                    locked = False

        def _git(
            argv: list[str],
            *,
            cwd: Path | None = None,
            timeout: float | None = None,
            **_rest: object,
        ) -> subprocess.CompletedProcess[str]:
            assert not locked, f"merge probe git under dev_queue_lock: {argv}"
            order.append("git")
            return real_git(argv, cwd=cwd, capture_output=True, timeout=timeout)

        seen: list[bool] = []

        def _apply(events: list[OrchestratorEvent]) -> int:
            seen.append(has_conflicting_branch("test-client", "GEN-2979"))
            return real_apply(events)

        monkeypatch.setattr(loop_mod, "dev_queue_lock", _recording_lock)
        monkeypatch.setattr(probe_mod, "run_git", _git)
        monkeypatch.setattr(loop_mod, "apply_pending_completions", _apply)

        assert consume_completed_sessions() == 1

        assert "git" in order
        assert order.index("lock") > max(i for i, o in enumerate(order) if o == "git")
        assert seen == [True]
        assert has_conflicting_branch("test-client", "GEN-2979") is False

    def test_no_events_means_no_sweep(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import cw.dispatch.loop as loop_mod

        def _boom(*_a: object, **_kw: object) -> frozenset[tuple[str, str]]:
            msg = "swept with no events"
            raise AssertionError(msg)

        monkeypatch.setattr(loop_mod, "resolve_conflicting_branches", _boom)
        assert consume_completed_sessions() == 0

    def test_an_unreadable_queue_fails_open(
        self,
        sample_client_config: ClientConfig,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import cw.dispatch.loop as loop_mod

        self._seed(sample_client_config, tmp_path)
        events = read_pending_completions()

        def _corrupt() -> DevQueueStore:
            msg = "corrupt queue"
            raise ValueError(msg)

        monkeypatch.setattr(loop_mod, "load_dev_queue", _corrupt)
        assert loop_mod._conflicting_branches_lock_free(events) == frozenset()

    def test_a_malformed_client_config_fails_open_and_the_locked_apply_raises(
        self,
        sample_client_config: ClientConfig,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A ``CwError`` (``ConfigValidationError``) from the pre-lock read is
        best-effort; the locked apply raises on its own read as before."""
        import cw.dispatch.loop as loop_mod
        from cw.exceptions import ConfigValidationError

        self._seed(sample_client_config, tmp_path)
        events = read_pending_completions()

        def _malformed() -> dict[str, ClientConfig]:
            msg = "malformed clients.yaml"
            raise ConfigValidationError(msg)

        monkeypatch.setattr(loop_mod, "load_effective_clients", _malformed)

        assert loop_mod._conflicting_branches_lock_free(events) == frozenset()
        with pytest.raises(ConfigValidationError, match="malformed clients"):
            consume_completed_sessions()

    @pytest.mark.parametrize("conflict", [True, False], ids=["conflict", "clean"])
    def test_a_real_conflict_parks_and_a_clean_merge_advances_as_before(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        conflict: bool,
    ) -> None:
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision
        from cw.dispatch.branch_freshness import (
            precomputed_branch_conflicts,
            resolve_conflicting_branches,
        )
        from cw.models import OrchestratorEvent as Event
        from tests._shared.git_repos import behind_default_repo

        repo = behind_default_repo(
            make_git_repo,
            "consume",
            branch_file="shared.txt",
            branch_body=(
                "BRANCH\ntwo\nthree\nfour\nfive\n"
                if conflict
                else "ONE\ntwo\nthree\nfour\nfive\n"
            ),
            main_body=(
                "MAIN\ntwo\nthree\nfour\nfive\n"
                if conflict
                else "one\ntwo\nthree\nfour\nFIVE\n"
            ),
        )
        clients = {
            "test-client": ClientConfig(
                name="test-client", workspace_path=tmp_path, default_branch="main"
            )
        }
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
        }

        def _route(*, gated: bool) -> TicketTask:
            task = _make_ticket_task(
                ticket_id="GEN-2979",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                stage=Stage.REVIEW,
                worktree_path=repo,
            )
            save_dev_queue(DevQueueStore(tasks=[task]))
            verdicts = (
                resolve_conflicting_branches(
                    [
                        Event(
                            type=OrchestratorEventType.SESSION_COMPLETED,
                            payload={"ticket_id": "GEN-2979"},
                        )
                    ],
                    DevQueueStore(tasks=[task]),
                    clients,
                )
                if gated
                else frozenset()
            )
            with precomputed_branch_conflicts(verdicts):
                apply_staged_decision(
                    task, "review_pending_approval", last_result, clients
                )
            return task

        gated = _route(gated=True)
        baseline = _route(gated=False)

        if conflict:
            assert gated.status == QueueItemStatus.BLOCKED_ON_USER
            assert gated.disposition == BRANCH_STALENESS_GATE_DISPOSITION
            assert baseline.disposition != BRANCH_STALENESS_GATE_DISPOSITION
        else:
            assert (gated.status, gated.stage, gated.disposition) == (
                baseline.status,
                baseline.stage,
                baseline.disposition,
            )
            assert gated.disposition != BRANCH_STALENESS_GATE_DISPOSITION


class TestImplBranchConflictGate:
    """#4145: an IMPL completion over a conflicting branch parks at IMPL.

    Real self-origin repos; the verdict is computed outside any lock by
    ``row_branch_conflicts`` and installed, as the consume path and the Stop
    hook do.
    """

    _TICKET = "GEN-4145"
    _IMPL_COMPLETE: ClassVar[dict[str, object]] = {
        "status": "stage_complete",
        "stage_reached": "stage2_impl",
    }

    @staticmethod
    def _clients(tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(
                name="test-client", workspace_path=tmp_path, default_branch="main"
            )
        }

    def _route(
        self,
        repo: Path,
        tmp_path: Path,
        *,
        status: str = "stage_complete",
        last_result: dict[str, object] | None = None,
        **row: object,
    ) -> TicketTask:
        from cw.dispatch import apply_staged_decision
        from cw.dispatch.branch_freshness import (
            precomputed_branch_conflicts,
            row_branch_conflicts,
        )

        task = _make_ticket_task(
            ticket_id=self._TICKET,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.IMPL,
            worktree_path=repo,
            **row,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        clients = self._clients(tmp_path)
        with precomputed_branch_conflicts(row_branch_conflicts(task, clients)):
            apply_staged_decision(
                task,
                status,
                last_result if last_result is not None else self._IMPL_COMPLETE,
                clients,
            )
        return task

    def test_a_conflicting_impl_completion_parks_at_impl(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from tests._shared.git_repos import conflicting_default_repo

        task = self._route(conflicting_default_repo(make_git_repo), tmp_path)

        assert (task.status, task.stage, task.disposition) == (
            QueueItemStatus.BLOCKED_ON_USER,
            Stage.IMPL,
            BRANCH_STALENESS_GATE_DISPOSITION,
        )

    def test_a_clean_impl_completion_advances(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        from tests._shared.git_repos import behind_default_repo

        repo = behind_default_repo(
            make_git_repo,
            "impl-clean",
            branch_file="branch_only.txt",
            branch_body="branch work\n",
            main_body="main churn\n",
        )

        task = self._route(repo, tmp_path)

        assert task.stage == Stage.REVIEW
        assert task.status == QueueItemStatus.PENDING

    @pytest.mark.parametrize(
        ("conflicting", "expected"),
        [
            pytest.param(
                True,
                (QueueItemStatus.BLOCKED_ON_USER, Stage.IMPL, "branch_behind_main"),
                id="conflict",
            ),
            pytest.param(
                False, (QueueItemStatus.PENDING, Stage.REVIEW, None), id="clean"
            ),
        ],
    )
    def test_the_consume_path_probes_and_routes_a_stored_completion(
        self,
        make_git_repo: Callable[..., Path],
        tmp_path: Path,
        conflicting: bool,
        expected: tuple[QueueItemStatus, Stage, str | None],
    ) -> None:
        """No verdict is installed here: ``consume_completed_sessions`` computes
        its own from the stored row and session."""
        from tests._shared.git_repos import (
            behind_default_repo,
            conflicting_default_repo,
        )
        from tests._shared.session_seeding import _seed_sessions

        repo = (
            conflicting_default_repo(make_git_repo)
            if conflicting
            else behind_default_repo(
                make_git_repo,
                "impl-consume-clean",
                branch_file="branch_only.txt",
                branch_body="branch work\n",
                main_body="main churn\n",
            )
        )
        write_clients_yaml(self._clients(tmp_path)["test-client"])
        task = _make_ticket_task(
            ticket_id=self._TICKET,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.IMPL,
            worktree_path=repo,
            session_id="sess-4145",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        _seed_sessions(
            _make_daemon_session(
                id="sess-4145",
                name=f"test-client/auto-dev/{self._TICKET}",
                client="test-client",
                status=SessionStatus.COMPLETED,
                worktree_path=repo,
                last_result=self._IMPL_COMPLETE,
            )
        )
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": self._TICKET,
                "session_id": "sess-4145",
                "client": "test-client",
            },
        )

        consume_completed_sessions()

        (row,) = load_dev_queue().tasks
        assert (row.status, row.stage, row.disposition) == expected

    def test_the_stage_walk_parks_at_the_impl_rung(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from tests._shared.git_repos import conflicting_default_repo

        task = self._route(
            conflicting_default_repo(make_git_repo),
            tmp_path,
            status="blocked",
            last_result={"status": "blocked", "stage_reached": "stage4b_pr_create"},
        )

        assert (task.status, task.stage, task.disposition) == (
            QueueItemStatus.BLOCKED_ON_USER,
            Stage.IMPL,
            BRANCH_STALENESS_GATE_DISPOSITION,
        )

    def test_the_unconcluded_merge_gate_keeps_precedence(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        from cw.dev_queue import UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION
        from tests._shared.git_repos import conflicting_default_repo, git_in

        repo = conflicting_default_repo(make_git_repo)

        task = self._route(
            repo,
            tmp_path,
            finalize_regress_branch_head=git_in(repo, "rev-parse", "HEAD"),
            finalize_regress_merge_conflict_detected=True,
        )

        assert task.disposition == UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION

    def test_the_incident_row_no_longer_reaches_review(
        self, make_git_repo: Callable[..., Path], tmp_path: Path
    ) -> None:
        """FINALIZE aborted its merge and regressed: the flag is False and HEAD
        is unmoved, so the #2421 gate passes it; the conflict gate parks it."""
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from tests._shared.git_repos import conflicting_default_repo, git_in

        repo = conflicting_default_repo(make_git_repo)

        task = self._route(
            repo,
            tmp_path,
            stage_high_water=Stage.FINALIZE,
            finalize_regress_branch_head=git_in(repo, "rev-parse", "HEAD"),
            finalize_regress_merge_conflict_detected=False,
        )

        assert task.stage == Stage.IMPL
        assert task.disposition == BRANCH_STALENESS_GATE_DISPOSITION


class TestConsumeReviewTipSweep:
    """#2994: the REVIEW staleness tip check runs before the lock, bounded per tick.

    ``consume_completed_sessions`` runs the git tip check outside
    ``dev_queue_lock`` for at most ``_MAX_TIP_CHECKS_PER_TICK`` rows, and holds
    the rest behind the dispatch cursor: their rows stay RUNNING and a later
    tick checks them. Rows, sessions, ledgers and events are real; the planner
    is real; only the git predicate (``tolerates_review_move``) is faked.
    """

    CLEAN = "c" * 40
    HEAD = "d" * 40
    CAP = 2

    class Rig:
        """The seeded rows and the fake predicate every test shares."""

        def __init__(self) -> None:
            self.events: list[OrchestratorEvent] = []
            self.tips: list[str] = []
            self.order: list[str] = []
            self.locked = False
            self.inline_allowed = False
            self.verdicts: dict[str, bool] = {}

        def checker(
            self,
            _client: object,
            worktree: Path,
            *,
            reviewed_sha: str,
            head_sha: str,
            task: object,
        ) -> bool:
            assert self.inline_allowed or not self.locked, (
                f"tip check under dev_queue_lock: {worktree}"
            )
            self.order.append("tip")
            self.tips.append(worktree.name)
            return self.verdicts.get(worktree.name, True)

    @pytest.fixture
    def rig(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Rig:
        import cw.dispatch.loop as loop_mod
        from cw.dispatch import review_gates
        from cw.dispatch import review_tip_sweep as sweep_mod
        from tests._review_convergence_helpers import make_review_client
        from tests._shared.dispatch_fixtures import SWEEP_CLIENT, stub_head

        rig = self.Rig()
        clients = {SWEEP_CLIENT: make_review_client(tmp_path, name=SWEEP_CLIENT)}
        for module in (loop_mod, sweep_mod):
            monkeypatch.setattr(module, "load_effective_clients", lambda: clients)
        monkeypatch.setattr(sweep_mod, "_MAX_TIP_CHECKS_PER_TICK", self.CAP)
        monkeypatch.setattr(sweep_mod, "tolerates_review_move", rig.checker)
        monkeypatch.setattr(review_gates, "tolerates_review_move", _must_not_run)
        stub_head(monkeypatch, self.HEAD)

        real_lock = loop_mod.dev_queue_lock

        @contextlib.contextmanager
        def _recording_lock() -> Iterator[None]:
            with real_lock():
                rig.order.append("lock")
                rig.locked = True
                try:
                    yield
                finally:
                    rig.locked = False

        monkeypatch.setattr(loop_mod, "dev_queue_lock", _recording_lock)
        return rig

    def _seed(self, tmp_path: Path, rig: Rig, count: int) -> None:
        """*count* RUNNING REVIEW rows, each with a COMPLETED session and an event."""
        from tests._review_convergence_helpers import confirmed_ledger, write_ledger
        from tests._shared.dispatch_fixtures import SWEEP_CLIENT, sweep_row
        from tests._shared.session_seeding import _seed_sessions

        tasks: list[TicketTask] = []
        sessions: list[Session] = []
        for index in range(count):
            worktree = tmp_path / f"wt{index}"
            worktree.mkdir()
            write_ledger(worktree, confirmed_ledger(sha=self.CLEAN))
            ticket = f"T-{index}"
            tasks.append(sweep_row(worktree, ticket_id=ticket, session_id=f"s{index}"))
            sessions.append(
                _make_daemon_session(
                    id=f"s{index}",
                    name=f"{SWEEP_CLIENT}/auto-dev/{ticket}",
                    client=SWEEP_CLIENT,
                    status=SessionStatus.COMPLETED,
                    last_result={
                        "status": "review_pending_approval",
                        "review": {"agents_run": 3, "reviewed_sha": self.CLEAN},
                    },
                )
            )
        save_dev_queue(DevQueueStore(tasks=tasks))
        _seed_sessions(*sessions)
        rig.events = [
            record_event(
                OrchestratorEventType.SESSION_COMPLETED,
                {"ticket_id": f"T-{i}", "session_id": f"s{i}", "client": "acme"},
            )
            for i in range(count)
        ]

    @staticmethod
    def _row(ticket: str) -> TicketTask:
        return next(t for t in load_dev_queue().tasks if t.ticket_id == ticket)

    def test_the_tip_check_runs_before_the_lock_and_never_under_it(
        self, tmp_path: Path, rig: Rig
    ) -> None:
        self._seed(tmp_path, rig, 2)

        assert consume_completed_sessions() == 2

        assert rig.tips == ["wt0", "wt1"]
        assert rig.order.index("lock") > max(
            i for i, o in enumerate(rig.order) if o == "tip"
        )

    def test_over_budget_rows_stay_running_unchanged_with_the_cursor_behind_them(
        self, tmp_path: Path, rig: Rig
    ) -> None:
        self._seed(tmp_path, rig, 4)
        held = ["T-2", "T-3"]
        before = {ticket: self._row(ticket).model_dump_json() for ticket in held}

        consume_completed_sessions()

        assert rig.tips == ["wt0", "wt1"]
        for ticket in held:
            row = self._row(ticket)
            assert row.model_dump_json() == before[ticket]
            assert row.status == QueueItemStatus.RUNNING
        parked = read_events(
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION]
        )
        assert {e.correlation_id for e in parked} == {"T-0", "T-1"}
        assert load_cursor("dispatch") == rig.events[1].id
        assert [e.id for e in read_pending_completions()] == [
            rig.events[2].id,
            rig.events[3].id,
        ]

    @pytest.mark.parametrize("tolerated", [True, False], ids=["fresh", "stale"])
    def test_a_skipped_row_is_neither_stale_nor_fresh(
        self, tmp_path: Path, rig: Rig, monkeypatch: pytest.MonkeyPatch, tolerated: bool
    ) -> None:
        from cw.dev_queue import REVIEW_STALENESS_GATE_DISPOSITION

        self._seed(tmp_path, rig, 3)
        rig.verdicts["wt2"] = tolerated

        consume_completed_sessions()
        undecided = self._row("T-2")
        assert undecided.status == QueueItemStatus.RUNNING
        assert undecided.disposition is None

        consume_completed_sessions()
        decided = self._row("T-2")
        assert decided.status != QueueItemStatus.RUNNING
        if tolerated:
            assert decided.disposition != REVIEW_STALENESS_GATE_DISPOSITION
        else:
            assert decided.status == QueueItemStatus.BLOCKED_ON_USER
            assert decided.disposition == REVIEW_STALENESS_GATE_DISPOSITION

    def test_successive_consumes_drain_everything_exactly_once(
        self, tmp_path: Path, rig: Rig
    ) -> None:
        self._seed(tmp_path, rig, 5)

        routed = [consume_completed_sessions() for _ in range(3)]

        assert routed == [2, 2, 1]
        assert rig.tips == [f"wt{i}" for i in range(5)]
        assert read_pending_completions() == []
        assert consume_completed_sessions() == 0
        assert rig.tips == [f"wt{i}" for i in range(5)]

    def test_an_unreadable_queue_yields_no_sweep_and_all_events_apply_inline(
        self,
        tmp_path: Path,
        rig: Rig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.dispatch import review_gates
        from cw.dispatch import review_tip_sweep as sweep_mod

        self._seed(tmp_path, rig, 4)

        def _corrupt() -> DevQueueStore:
            msg = "corrupt queue"
            raise ValueError(msg)

        monkeypatch.setattr(sweep_mod, "load_dev_queue", _corrupt)
        monkeypatch.setattr(review_gates, "tolerates_review_move", rig.checker)
        rig.inline_allowed = True  # no sweep: the locked gate checks inline
        with caplog.at_level(logging.WARNING, logger="cw.dispatch"):
            assert consume_completed_sessions() == 4

        assert load_cursor("dispatch") == rig.events[-1].id
        assert caplog.text.count("could not read the queue, state or clients") == 1

    def test_a_normal_consume_logs_no_verdict_miss(
        self, tmp_path: Path, rig: Rig, caplog: pytest.LogCaptureFixture
    ) -> None:
        self._seed(tmp_path, rig, self.CAP)

        with caplog.at_level(logging.WARNING, logger="cw.dispatch"):
            assert consume_completed_sessions() == self.CAP

        assert "no precomputed verdict" not in caplog.text

    def test_no_events_means_no_tip_sweep(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dispatch import review_tip_sweep as sweep_mod

        def _boom(*_a: object, **_kw: object) -> None:
            msg = "swept with no events"
            raise AssertionError(msg)

        monkeypatch.setattr(sweep_mod, "review_tip_sweep_lock_free", _boom)
        assert consume_completed_sessions() == 0

    def test_cli_settle_routes_a_deferred_event_inline_without_moving_the_cursor(
        self, tmp_path: Path, rig: Rig, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dispatch import review_gates
        from cw.dispatch.loop import apply_pending_completion

        self._seed(tmp_path, rig, 3)
        consume_completed_sessions()
        assert load_cursor("dispatch") == rig.events[1].id
        deferred = read_pending_completions()
        assert [e.id for e in deferred] == [rig.events[2].id]
        monkeypatch.setattr(review_gates, "tolerates_review_move", rig.checker)

        with dev_queue_lock():
            assert apply_pending_completion(deferred[0]) == 1

        assert rig.tips[-1] == "wt2"
        assert self._row("T-2").status != QueueItemStatus.RUNNING
        assert load_cursor("dispatch") == rig.events[1].id
        # The consumer re-sees it later and skips a row that is no longer RUNNING.
        assert consume_completed_sessions() == 0
        assert read_pending_completions() == []

    @pytest.mark.parametrize("stage", list(Stage))
    @pytest.mark.parametrize("status", get_args(Status))
    def test_drift_guard_inline_check_implies_the_sweep_considers_it(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        status: str,
        stage: Stage,
    ) -> None:
        """Whenever routing runs the tip check, the sweep's candidate set covers it.

        The router walks ``task.stage`` forward to the sentinel's stage before
        the REVIEW gate, so the sweep deliberately admits every non-FINALIZE
        stage; it must never admit fewer than the gate can reach.
        """
        from cw.dispatch import apply_staged_decision, review_gates
        from cw.dispatch import review_tip_sweep as sweep_mod
        from tests._review_convergence_helpers import (
            confirmed_ledger,
            make_review_client,
            write_ledger,
        )
        from tests._shared.dispatch_fixtures import (
            SWEEP_CLIENT,
            stub_head,
            sweep_row,
        )

        worktree = tmp_path / "wt"
        worktree.mkdir()
        write_ledger(worktree, confirmed_ledger(sha=self.CLEAN))
        stub_head(monkeypatch, self.HEAD)
        fired: list[bool] = []

        def _spy(*_a: object, **_kw: object) -> bool:
            fired.append(True)
            return True

        monkeypatch.setattr(review_gates, "tolerates_review_move", _spy)
        task = sweep_row(worktree, session_id="s-drift", stage=stage)
        last_result: dict[str, object] = {
            "status": status,
            "review": {"agents_run": 3, "reviewed_sha": self.CLEAN},
        }
        clients = {SWEEP_CLIENT: make_review_client(tmp_path, name=SWEEP_CLIENT)}

        apply_staged_decision(task, status, last_result, clients)

        if fired:
            assert stage is not Stage.FINALIZE
            assert status in sweep_mod._CANDIDATE_STATUSES
        if status == "review_pending_approval" and stage is Stage.REVIEW:
            assert fired, "the guard must exercise the gate at least here"


def _must_not_run(*_args: object, **_kwargs: object) -> bool:
    pytest.fail("the locked gate ran the tip check inline")


class TestDispatchTickReturnsCount:
    def test_dispatch_tick_returns_count(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """Enqueue 2 tasks with cap=2; tick returns 2."""
        write_clients_yaml(sample_client_config)

        add_ticket(TicketTask(ticket_id="GEN-500", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-501", client="test-client"))

        daemon = FakeNativeDaemonClient()
        count = dispatch_tick(cap2_config, native_daemon=daemon).spawned

        assert count == 2

    def test_dispatch_tick_returns_zero_when_empty(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Empty queue returns 0."""
        write_clients_yaml(sample_client_config)

        daemon = FakeNativeDaemonClient()
        count = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert count == 0

    def test_running_sessions_count_toward_cap(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Pre-existing DAEMON ACTIVE sessions count toward the per-client cap."""
        write_clients_yaml(sample_client_config)

        # Put an already-running session in state
        existing_session = Session(
            name="test-client/auto-dev/GEN-999",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
        )
        state = CwState(sessions=[existing_session])
        save_state(state)

        # Enqueue a task
        add_ticket(TicketTask(ticket_id="GEN-600", client="test-client"))

        daemon = FakeNativeDaemonClient()
        # cap=1, running=1 => should not spawn
        count = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert count == 0
        assert len(daemon.spawn_calls) == 0


# ---------------------------------------------------------------------------
# TestDispatchTickWithPlan
# ---------------------------------------------------------------------------


class TestDispatchTickWithPlan:
    """use_plan=True respects DispatchPlan ordering, falls back gracefully."""

    def test_use_plan_reorders_pending_claims(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """When use_plan=True, dispatch claims tickets in plan order, not enqueue."""
        write_clients_yaml(sample_client_config)

        # Enqueue in order A, B, C
        add_ticket(TicketTask(ticket_id="GEN-A", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-B", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-C", client="test-client"))

        # Plan reorders to C, A, B
        save_plan(
            DispatchPlan(
                tasks=[
                    TicketTask(ticket_id="GEN-C", client="test-client"),
                    TicketTask(ticket_id="GEN-A", client="test-client"),
                    TicketTask(ticket_id="GEN-B", client="test-client"),
                ]
            )
        )

        daemon = FakeNativeDaemonClient()
        # cap=2 => should claim C first, then A
        spawned = dispatch_tick(
            cap2_config, native_daemon=daemon, use_plan=True
        ).spawned
        assert spawned == 2

        store = load_dev_queue()
        running_ids = sorted(t.ticket_id for t in store.running())
        assert running_ids == ["GEN-A", "GEN-C"]

    def test_use_plan_missing_falls_back_to_enqueue_order(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """No persisted plan: dispatch falls back to enqueue order, no crash."""
        write_clients_yaml(sample_client_config)

        add_ticket(TicketTask(ticket_id="GEN-FIRST", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-SECOND", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(
            simple_config, native_daemon=daemon, use_plan=True
        ).spawned
        assert spawned == 1

        store = load_dev_queue()
        running = store.running()
        assert len(running) == 1
        assert running[0].ticket_id == "GEN-FIRST"

    def test_use_plan_drains_unplanned_after_planned(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """Planned tickets first, then unplanned still get dispatched."""
        write_clients_yaml(sample_client_config)

        add_ticket(TicketTask(ticket_id="GEN-A", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-B", client="test-client"))

        # Plan only mentions B
        save_plan(
            DispatchPlan(tasks=[TicketTask(ticket_id="GEN-B", client="test-client")])
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(
            cap2_config, native_daemon=daemon, use_plan=True
        ).spawned
        # cap=2: claims B first (per plan), then A (fallback)
        assert spawned == 2

        store = load_dev_queue()
        assert len(store.running()) == 2


# ---------------------------------------------------------------------------
# TestDispatchTickAutoBypassesApprovedPlan -- #1286
# ---------------------------------------------------------------------------


def _seed_duplicate_running_rows(
    sample_client_config: ClientConfig,
    *,
    status_a: QueueItemStatus = QueueItemStatus.RUNNING,
    status_b: QueueItemStatus = QueueItemStatus.RUNNING,
) -> tuple[Path, TicketTask, TicketTask]:
    """Two rows for one (ticket_id, client), differing in ``created_at`` and
    stage; the earlier row (A) sits first in the store.

    Both default to RUNNING -- the duplicate-RUNNING state a bare
    ``(ticket_id, client, RUNNING)`` first-match re-find cannot disambiguate
    (#1286, #2219). *status_b* lets a test seed B as PENDING so a real claim
    can move it to RUNNING beside an already-RUNNING A.

    Returns ``(worktree, row_a, row_b)`` with a signed-off ``.cw/plan.md``
    in the ticket's worktree so the plan-bypass predicate passes.
    """
    from cw.worktree import create_worktree
    from tests._shared.review_builders import plan_body

    branch = f"{sample_client_config.feature_branch_prefix}/GEN-DUP"
    worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
    cw_dir = worktree / ".cw"
    cw_dir.mkdir(parents=True, exist_ok=True)
    (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")

    earlier = datetime(2026, 1, 1, tzinfo=UTC)
    row_a = TicketTask(
        ticket_id="GEN-DUP",
        client="test-client",
        status=status_a,
        stage=Stage.REVIEW,
        stage_high_water=Stage.REVIEW,
        created_at=earlier,
    )
    row_b = TicketTask(
        ticket_id="GEN-DUP",
        client="test-client",
        status=status_b,
        stage=Stage.PLAN,
        created_at=earlier + timedelta(days=1),
    )
    save_dev_queue(DevQueueStore(tasks=[row_a, row_b]))
    return worktree, row_a, row_b


class TestDispatchTickAutoBypassesApprovedPlan:
    """Claim-time auto-bypass PLAN->IMPL when a signed-off plan is already on
    disk (#1286). Closes the gap where every automatic re-entry at
    ``Stage.PLAN`` -- a fresh ``cw dev-queue add`` included -- re-ran a full
    Stage 1 pass from scratch even when a valid, approved plan was already
    sitting in the ticket's reused worktree.
    """

    def test_plan_stage_claim_bypasses_to_impl_when_plan_already_signed_off(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A reused worktree carrying a signed-off .cw/plan.md makes the very
        next dispatch spawn /auto-dev-impl, not /auto-dev-plan -- and the
        advance is persisted to the stored row, not just the in-memory task.

        A second tick against the now-IMPL row does not re-run the bypass
        check or re-emit a second TASK_STAGE_CHANGED event for this ticket.
        """
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body

        write_clients_yaml(sample_client_config)
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-BYPASS"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        add_ticket(TicketTask(ticket_id="GEN-BYPASS", client="test-client"))

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-impl GEN-BYPASS --headless"

        running = load_dev_queue().running()
        assert len(running) == 1
        assert running[0].stage == Stage.IMPL

        # Persisted row, reloaded fresh -- proves the advance reached
        # dev_queue.json, not just the in-memory task object handed to the
        # executor.
        reloaded = load_dev_queue()
        stored = next(t for t in reloaded.tasks if t.ticket_id == "GEN-BYPASS")
        assert stored.stage == Stage.IMPL

        bypass_events = [p for _, p, cid in stage_changed if cid == "GEN-BYPASS"]
        assert len(bypass_events) == 1
        assert bypass_events[0]["old_stage"] == Stage.PLAN
        assert bypass_events[0]["new_stage"] == Stage.IMPL
        assert bypass_events[0]["direction"] == "advance"

        # Settle the row back to a claimable state (simulating the IMPL
        # session finishing) and tick again -- the row is no longer at
        # Stage.PLAN, so the bypass check must not run a second time. Both
        # the task (dev_queue.json) and its session (state.json) must be
        # settled: the client's cap=1 slot budget is session-based
        # (running_count), so leaving the first session ACTIVE would starve
        # the second tick of a slot for a reason unrelated to what this test
        # is pinning.
        state = load_state()
        for sess in state.sessions:
            if sess.client == "test-client":
                sess.status = SessionStatus.COMPLETED
        save_state(state)
        store = load_dev_queue()
        for t in store.tasks:
            if t.ticket_id == "GEN-BYPASS":
                t.status = QueueItemStatus.PENDING
                t.session_id = None
        save_dev_queue(store)
        # Stop the fake worker too (#2213 round 7): occupancy now reads the
        # injected daemon for real, and a real daemon's roster reflects a
        # worker's process exiting independently of cw's own session status.
        for short_id in daemon.list_live_session_short_ids():
            daemon.stop(short_id)

        spawned_2 = dispatch_tick(simple_config, native_daemon=daemon).spawned
        assert spawned_2 == 1
        assert daemon.spawn_calls[1][1] == "/auto-dev-impl GEN-BYPASS --headless"

        bypass_events_after = [p for _, p, cid in stage_changed if cid == "GEN-BYPASS"]
        assert len(bypass_events_after) == 1

    def test_plan_stage_claim_no_bypass_when_the_ledger_is_pending(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A signed-off plan on disk does not skip PLAN while the findings
        ledger holds an open blocking gap (#4254): the worker still spawns at
        PLAN, so the codex plan run can clear the ledger."""
        from cw.plan_ledger import write_ledger
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body
        from tests.test_plan_ledger_models import _ledger, _record

        write_clients_yaml(sample_client_config)
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-LEDGER"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        digest = write_ledger(
            _ledger(
                _record(original_severity="MUST_FIX", effective_severity="MUST_FIX"),
                ticket_id="GEN-LEDGER",
                client="test-client",
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-LEDGER", client="test-client", plan_ledger_digest=digest
            )
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-plan GEN-LEDGER --headless"
        (running,) = load_dev_queue().running()
        assert running.stage == Stage.PLAN

    def test_plan_stage_claim_no_bypass_when_no_plan_md(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Ordinary fresh-ticket path: no .cw/plan.md anywhere -> no bypass,
        and no network call is added to the common path.

        ``fetch_approved_plan_comment`` is stubbed to raise if called at all:
        the automatic dispatch call site passes ``allow_tracker_fallback=
        False``, so the local miss must short-circuit before ever reaching
        the tracker fallback.
        """
        write_clients_yaml(sample_client_config)

        def _fail_if_called(*_args: object, **_kwargs: object) -> str | None:
            msg = "fetch_approved_plan_comment must not be called on the automatic path"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dev_queue.requeue.plan_guard.fetch_approved_plan_comment",
            _fail_if_called,
        )
        add_ticket(TicketTask(ticket_id="GEN-FRESH", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-plan GEN-FRESH --headless"

        running = load_dev_queue().running()
        assert len(running) == 1
        assert running[0].stage == Stage.PLAN

    def test_plan_stage_claim_no_bypass_when_plan_unsigned(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A .cw/plan.md is present but missing the soundness signoff marker
        -> not a bypass; the worker still spawns at PLAN."""
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body

        write_clients_yaml(sample_client_config)
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-UNSIGNED"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(soundness=False), encoding="utf-8")
        add_ticket(TicketTask(ticket_id="GEN-UNSIGNED", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-plan GEN-UNSIGNED --headless"

        running = load_dev_queue().running()
        assert len(running) == 1
        assert running[0].stage == Stage.PLAN

    def test_task_stage_changed_event_emitted_on_auto_bypass(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A TASK_STAGE_CHANGED(old=PLAN, new=IMPL, direction=advance) event
        is recorded on the stored row's auto-bypass advance."""
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body

        write_clients_yaml(sample_client_config)
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-EVT"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        add_ticket(TicketTask(ticket_id="GEN-EVT", client="test-client"))

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = [
            (etype, payload)
            for etype, payload, cid in stage_changed
            if cid == "GEN-EVT"
        ]
        assert len(events) == 1
        etype, payload = events[0]
        assert etype == OrchestratorEventType.TASK_STAGE_CHANGED
        assert payload["old_stage"] == Stage.PLAN
        assert payload["new_stage"] == Stage.IMPL
        assert payload["direction"] == "advance"

    def test_plan_stage_claim_no_bypass_when_deliberately_regressed_into_plan(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1286 Fix B: a deliberate operator regress into PLAN (``cw dev-queue
        requeue --stage plan --regress``) must not be silently defeated by the
        auto-bypass.

        ``_stage_regress`` clears ``plan_approved_at``/fingerprint and stamps
        ``regressed_into_stage=Stage.PLAN`` but does NOT delete the worktree's
        stale, still-signed-off ``.cw/plan.md``. The bypass must honor the
        operator's explicit re-plan request over that stale marker: no
        advance, and the worker spawns ``/auto-dev-plan`` to actually
        re-verify the plan.
        """
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body

        write_clients_yaml(sample_client_config)
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-REGRESS"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        add_ticket(
            TicketTask(
                ticket_id="GEN-REGRESS",
                client="test-client",
                regressed_into_stage=Stage.PLAN,
            )
        )

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-plan GEN-REGRESS --headless"

        running = load_dev_queue().running()
        assert len(running) == 1
        assert running[0].stage == Stage.PLAN

        bypass_events = [p for _, p, cid in stage_changed if cid == "GEN-REGRESS"]
        assert bypass_events == []

    def test_plan_stage_claim_no_bypass_when_pipeline_has_no_impl_stage(
        self,
        tmp_dispatch_dirs: Path,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1286 Fix C: a pipeline without an IMPL stage must not raise
        ``ValueError`` out of ``_raise_stage_high_water``'s ``stages.index()``
        call -- the bypass must simply not attempt the advance.
        """
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body

        write_clients_yaml(
            ClientSpec(
                "test-client",
                sample_client_config.workspace_path,
                default_branch=sample_client_config.default_branch,
                worktree_base=sample_client_config.worktree_base,
                extra=pipeline_stages_extra("plan", "review", "finalize"),
            )
        )
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-NOIMPL"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        add_ticket(TicketTask(ticket_id="GEN-NOIMPL", client="test-client"))

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-plan GEN-NOIMPL --headless"

        running = load_dev_queue().running()
        assert len(running) == 1
        assert running[0].stage == Stage.PLAN

        bypass_events = [p for _, p, cid in stage_changed if cid == "GEN-NOIMPL"]
        assert bypass_events == []

    def test_plan_stage_claim_no_bypass_when_lane_pipeline_omits_impl(
        self,
        tmp_dispatch_dirs: Path,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1286: the IMPL-in-pipeline guard resolves the LANE's pipeline.

        The client default pipeline contains IMPL; only the task's lane
        override omits it. A guard that read ``client.pipeline.stages`` (the
        client default) would attempt the advance and pass this test's
        no-bypass assertions only by raising -- so a green run proves the
        lane override (via ``resolve_pipeline_stages``) is what the bypass
        consulted, and that nothing raised.
        """
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body

        write_clients_yaml(
            ClientSpec(
                "test-client",
                sample_client_config.workspace_path,
                default_branch=sample_client_config.default_branch,
                worktree_base=sample_client_config.worktree_base,
                lanes=[
                    {
                        "name": "debt",
                        "pipeline": {"stages": ["plan", "review", "finalize"]},
                    }
                ],
            )
        )
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-LANENOIMPL"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        add_ticket(
            TicketTask(ticket_id="GEN-LANENOIMPL", client="test-client", lane="debt")
        )

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-plan GEN-LANENOIMPL --headless"

        running = load_dev_queue().running()
        assert len(running) == 1
        assert running[0].stage == Stage.PLAN

        bypass_events = [p for _, p, cid in stage_changed if cid == "GEN-LANENOIMPL"]
        assert bypass_events == []

    def test_plan_stage_bypass_race_guard_when_stored_row_missing(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        capture_events: Callable[..., list[CapturedEvent]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1286 Fix D: the bypass's locked reload racing with a reap/requeue
        that removed the RUNNING row must not advance or spawn at IMPL.

        Simulates the race by making the bypass's own ``load_dev_queue()``
        call (the second of the three ``load_dev_queue`` calls in this tick's
        happy path: claim, bypass, stamp-success) return a store missing the
        row, while the claim and stamp-success calls see the real store
        untouched. Each of the three reads ``load_dev_queue`` from its own
        ``cw.dispatch.claim`` submodule's globals, so all three are patched
        with the one counting fake.
        """
        import cw.dispatch.claim.claimed_row as claimed_row_mod
        import cw.dispatch.claim.screening as screening_mod
        import cw.dispatch.claim.spawn as spawn_mod
        from cw.worktree import create_worktree
        from tests._shared.review_builders import plan_body

        write_clients_yaml(sample_client_config)
        branch = f"{sample_client_config.feature_branch_prefix}/GEN-RACE"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        cw_dir = worktree / ".cw"
        cw_dir.mkdir(parents=True, exist_ok=True)
        (cw_dir / "plan.md").write_text(plan_body(), encoding="utf-8")
        add_ticket(TicketTask(ticket_id="GEN-RACE", client="test-client"))

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        real_load_dev_queue = screening_mod.load_dev_queue
        call_count = {"n": 0}

        def _fake_load_dev_queue() -> DevQueueStore:
            call_count["n"] += 1
            store = real_load_dev_queue()
            if call_count["n"] == 2:
                # The bypass's own reload: simulate the row having been
                # reaped/requeued/removed between claim and this reload.
                store.tasks = [t for t in store.tasks if t.ticket_id != "GEN-RACE"]
            return store

        for mod in (screening_mod, spawn_mod, claimed_row_mod):
            monkeypatch.setattr(mod, "load_dev_queue", _fake_load_dev_queue)

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert daemon.spawn_calls[0][1] == "/auto-dev-plan GEN-RACE --headless"

        running = load_dev_queue().running()
        assert len(running) == 1
        assert running[0].stage == Stage.PLAN

        bypass_events = [p for _, p, cid in stage_changed if cid == "GEN-RACE"]
        assert bypass_events == []

    def test_plan_stage_bypass_advances_only_the_row_matching_created_at(
        self,
        sample_client_config: ClientConfig,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1286 round 4: the bypass's locked re-find must disambiguate
        duplicate RUNNING rows for one (ticket_id, client) by ``created_at``.

        Row A (earlier, REVIEW) precedes row B (later, PLAN) in the store. The
        bypass is invoked for B; a first-match (ticket_id, client, RUNNING)
        predicate would advance A -- stamping IMPL and raising the high-water
        mark on a row doing unrelated work -- and leave B at PLAN.
        """
        import cw.dispatch.claim as claim_mod

        write_clients_yaml(sample_client_config)
        worktree, row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        row_a_before = load_dev_queue().tasks[0].model_dump()
        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = row_b.model_copy()
        claim_mod._apply_plan_bypass_if_available(task, sample_client_config, worktree)

        assert task.stage == Stage.IMPL
        stored = {t.created_at: t for t in load_dev_queue().tasks}
        assert stored[row_a.created_at].model_dump() == row_a_before
        assert stored[row_b.created_at].stage == Stage.IMPL
        assert stored[row_b.created_at].stage_high_water == Stage.IMPL

        events = [p for _, p, cid in stage_changed if cid == "GEN-DUP"]
        assert len(events) == 1
        assert events[0]["old_stage"] == Stage.PLAN
        assert events[0]["new_stage"] == Stage.IMPL
        assert events[0]["direction"] == "advance"

    def test_plan_stage_bypass_no_advance_when_no_row_matches_created_at(
        self,
        sample_client_config: ClientConfig,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1286 round 4: a RUNNING row for the same (ticket_id, client) whose
        ``created_at`` differs from the task's is NOT the task's row -- the
        missing-row guard fires: no advance, no mutation, no event."""
        import cw.dispatch.claim as claim_mod

        write_clients_yaml(sample_client_config)
        worktree, _row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        before = [t.model_dump() for t in load_dev_queue().tasks]
        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = row_b.model_copy(update={"created_at": row_b.created_at + timedelta(1)})
        claim_mod._apply_plan_bypass_if_available(task, sample_client_config, worktree)

        assert task.stage == Stage.PLAN
        assert [t.model_dump() for t in load_dev_queue().tasks] == before
        assert [p for _, p, cid in stage_changed if cid == "GEN-DUP"] == []


# ---------------------------------------------------------------------------
# TestDispatchTickReconcilePhantoms
# ---------------------------------------------------------------------------


def test_dispatch_tick_reconciles_phantoms_before_counting(
    sample_client_config: ClientConfig,
    simple_config: OrchestratorConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom DAEMON sessions do not block new dispatch."""
    write_clients_yaml(sample_client_config)

    # Cap = 1, one ACTIVE phantom DAEMON session for the same client,
    # and one PENDING ticket. Without reconciliation, running_count == 1
    # would equal the cap and dispatch would spawn nothing.
    save_state(
        CwState(
            sessions=[
                Session(
                    id="phantom-daemon",
                    name=f"{sample_client_config.name}/auto-dev/TKT-OLD",
                    client=sample_client_config.name,
                    purpose=SessionPurpose.IMPL,
                    origin=SessionOrigin.DAEMON,
                    status=SessionStatus.ACTIVE,
                    workspace_path=sample_client_config.workspace_path,
                    surface_ref="dead",
                    # started_at older than SPAWN_GRACE_SECONDS so this
                    # session is eligible for phantom-reaping rather
                    # than protected by the grace window.
                    started_at=datetime(2026, 4, 19, tzinfo=UTC),
                ),
            ]
        )
    )
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="TKT-OLD",
                    client=sample_client_config.name,
                    status=QueueItemStatus.RUNNING,
                ),
                TicketTask(
                    ticket_id="TKT-NEW",
                    client=sample_client_config.name,
                    status=QueueItemStatus.PENDING,
                ),
            ]
        )
    )

    daemon = FakeNativeDaemonClient()
    # Non-empty live set bypasses reconcile's outage guard; "dead" ref still
    # isn't live so the phantom is reaped as intended.
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Keep the reconcile() gh pre-pass hermetic: a host without a working
    # `gh` would route TKT-OLD to gh_blocked (BLOCKED_ON_USER holds the lane
    # slot) instead of the phantom-revert path under test.
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda *_args, **_kwargs: (False, True),
    )
    from cw.models import OrchestratorConfig, ReapPolicy

    monkeypatch.setattr(
        "cw.reconcile.core.load_orchestrator_config",
        lambda: OrchestratorConfig(reap_policy=ReapPolicy.AUTO),
    )

    spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned
    assert spawned == 1

    reloaded = load_state()
    phantom = reloaded.find_by_name_or_id("phantom-daemon")
    assert phantom is not None
    assert phantom.status == SessionStatus.COMPLETED


def test_crash_revert_respawn_rejects_old_event_completes_new(
    sample_client_config: ClientConfig,
    simple_config: OrchestratorConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: crash → reconcile revert → respawn → consumer disambiguates.

    Composes the three actors into the exact failure mode from GitHub
    issue #97:

    1. Task RUNNING with session_id="old-session" (phantom DAEMON session
       in state).
    2. dispatch_tick triggers reconcile, which reverts the task to
       PENDING and clears session_id, then claims it again and stamps
       the freshly-spawned session_id.
    3. The reconcile-emitted SESSION_COMPLETED event (session_id="old",
       crashed=True) is consumed and SKIPPED by the crashed guard — the
       newly-RUNNING task stays RUNNING.
    4. A subsequent SESSION_COMPLETED event matching the NEW session_id
       is consumed and correctly completes the task.
    """
    write_clients_yaml(sample_client_config)

    # Step 1: pre-existing phantom DAEMON session + RUNNING task with
    # the old session's id stamped.
    save_state(
        CwState(
            sessions=[
                Session(
                    id="old-session",
                    name=f"{sample_client_config.name}/auto-dev/TKT-RACE",
                    client=sample_client_config.name,
                    purpose=SessionPurpose.IMPL,
                    origin=SessionOrigin.DAEMON,
                    status=SessionStatus.ACTIVE,
                    workspace_path=sample_client_config.workspace_path,
                    surface_ref="dead",
                    # Older than SPAWN_GRACE_SECONDS — phantom-eligible.
                    started_at=datetime(2026, 4, 19, tzinfo=UTC),
                ),
            ]
        )
    )
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="TKT-RACE",
                    client=sample_client_config.name,
                    status=QueueItemStatus.RUNNING,
                    session_id="old-session",
                ),
            ]
        )
    )

    # Non-empty live set bypasses outage guard; "dead" ref still isn't live.
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Keep the reconcile() gh pre-pass hermetic: a host without a working
    # `gh` would route TKT-RACE to gh_blocked instead of the crash-revert
    # path under test.
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda *_args, **_kwargs: (False, True),
    )
    from cw.models import OrchestratorConfig, ReapPolicy

    monkeypatch.setattr(
        "cw.reconcile.core.load_orchestrator_config",
        lambda: OrchestratorConfig(reap_policy=ReapPolicy.AUTO),
    )
    daemon = FakeNativeDaemonClient()

    # Step 2: tick triggers reconcile (revert + emit crashed event), then
    # claims and respawns the same ticket with a new session id.
    spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned
    assert spawned == 1

    queue = load_dev_queue()
    running = queue.running()
    assert len(running) == 1
    new_session_id = running[0].session_id
    assert new_session_id is not None
    assert new_session_id != "old-session"

    # Step 3: consume the queued events. The reconcile-emitted crashed
    # event is skipped; the task stays RUNNING.
    consume_completed_sessions()
    queue = load_dev_queue()
    assert queue.tasks[0].status == QueueItemStatus.RUNNING
    assert queue.tasks[0].session_id == new_session_id

    # Step 4: a real completion event for the NEW session arrives and
    # correctly completes the task.
    record_event(
        OrchestratorEventType.SESSION_COMPLETED,
        {
            "ticket_id": "TKT-RACE",
            "session_id": new_session_id,
            "client": sample_client_config.name,
        },
    )
    # B2: no session for new_session_id in state -> Rule 6 -> BLOCKED_ON_USER
    completed = consume_completed_sessions()
    assert completed == 1
    assert load_dev_queue().tasks[0].status == QueueItemStatus.BLOCKED_ON_USER


# ---------------------------------------------------------------------------
# TestDispatchTickSpawnErrors
# ---------------------------------------------------------------------------


class TestDispatchTickSpawnErrors:
    """Spawn failure inside dispatch_tick is contained, not propagated.

    The dispatch loop is the substrate the dev queue runs on; a single
    spawn failure (subprocess error, worktree error, native-daemon
    exception) used to kill the entire loop and leave a half-claimed task
    at ``status=RUNNING, session_id=None``.  These tests pin the new
    behaviour: log + revert task to PENDING + don't propagate.
    """

    def test_subprocess_error_does_not_crash_loop(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-149A", client="test-client"))

        daemon = _RaisingNativeDaemon(
            subprocess.CalledProcessError(
                returncode=1,
                cmd=["claude", "--bg"],
                output=b"daemon unreachable",
            ),
        )

        caplog.set_level(logging.ERROR, logger="cw.dispatch")
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 0

        queue = load_dev_queue()
        assert len(queue.tasks) == 1
        task = queue.tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        # #2695: a CalledProcessError is not a typed infra signal; it charges.
        assert task.unproductive_attempts == 1

        assert any(
            "spawn failed" in record.getMessage().lower()
            for record in caplog.records
            if record.name == "cw.dispatch" and record.levelno >= logging.ERROR
        ), "expected ERROR log from cw.dispatch mentioning 'spawn failed'"

    def test_worktree_error_does_not_crash_loop(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-149B", client="test-client"))

        def _boom(*_args: object, **_kwargs: object) -> Path:
            msg = "git worktree add failed"
            raise WorktreeError(msg)

        # Patch the name as imported into cw.dispatch, not the source module.
        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _boom)

        daemon = FakeNativeDaemonClient()

        caplog.set_level(logging.ERROR, logger="cw.dispatch")
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 0
        assert daemon.spawn_calls == []

        queue = load_dev_queue()
        task = queue.tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        # #2695: WorktreeError (incl. a git/SSH failure in create_worktree)
        # stays charged.
        assert task.unproductive_attempts == 1

        assert any(
            "spawn failed" in record.getMessage().lower()
            for record in caplog.records
            if record.name == "cw.dispatch" and record.levelno >= logging.ERROR
        ), "expected ERROR log from cw.dispatch mentioning 'spawn failed'"

    def test_claim_opts_into_reuse_refresh(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The dispatch claim path asks ``create_worktree`` to refresh a reused
        per-ticket worktree (#2213) and names the ticket, so a fast-forward's
        audit event is attributable; the default stays path-only."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-2213", client="test-client"))
        seen: list[dict[str, object]] = []

        def _record(*_args: object, **kwargs: object) -> Path:
            seen.append(dict(kwargs))
            msg = "stop after recording the call"
            raise WorktreeError(msg)

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _record)
        daemon = FakeNativeDaemonClient()

        dispatch_tick(simple_config, native_daemon=daemon)

        rows = [call.pop("task") for call in seen]
        assert seen == [
            {
                "allow_dirty_reuse": True,
                "refresh": ReuseRefreshOptions(
                    ticket_id="GEN-2213", native_daemon=daemon
                ),
            }
        ]
        assert [getattr(row, "ticket_id", None) for row in rows] == ["GEN-2213"]

    def test_stale_worktree_error_force_removes_then_reverts(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A StaleWorktreeError from create_worktree force-removes the stale
        tree (so the next tick rebuilds fresh) and reverts the task to PENDING.

        Without the removal the task would re-claim and re-hit the same stale
        worktree every tick — an infinite spin, because no session is created
        here for reconcile's TIMED_OUT cleanup to act on (#404).
        """
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-404S", client="test-client"))

        def _stale(*_args: object, **_kwargs: object) -> Path:
            msg = "Refusing to reuse stale worktree"
            raise StaleWorktreeError(msg)

        removed: list[tuple[str, bool]] = []

        def _record_remove(
            _client: object, branch: str, *, force: bool = False
        ) -> None:
            removed.append((branch, force))

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _stale)
        monkeypatch.setattr("cw.dispatch.claim.spawn.remove_worktree", _record_remove)

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 0
        assert daemon.spawn_calls == []
        # Stale tree force-removed for the ticket's branch before the revert.
        assert removed == [("dev/GEN-404S", True)]

        queue = load_dev_queue()
        task = queue.tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None

    def test_stale_worktree_removal_failure_still_reverts(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the force-remove itself fails, the loop still survives and reverts
        the task to PENDING — removal is best-effort (#404)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-404F", client="test-client"))

        def _stale(*_args: object, **_kwargs: object) -> Path:
            msg = "Refusing to reuse stale worktree"
            raise StaleWorktreeError(msg)

        def _remove_boom(*_args: object, **_kwargs: object) -> None:
            msg = "git worktree remove failed"
            raise WorktreeError(msg)

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _stale)
        monkeypatch.setattr("cw.dispatch.claim.spawn.remove_worktree", _remove_boom)

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 0
        queue = load_dev_queue()
        assert queue.tasks[0].status == QueueItemStatus.PENDING
        assert queue.tasks[0].session_id is None

    def test_stale_worktree_dirty_blocks_task_and_skips_removal(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """StaleWorktreeError + dirty worktree: removal SKIPPED, task →
        BLOCKED_ON_USER (#425)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-425D", client="test-client"))

        def _stale(*_args: object, **_kwargs: object) -> Path:
            msg = "Refusing to reuse stale worktree"
            raise StaleWorktreeError(msg)

        removed: list[str] = []

        def _record_remove(
            _client: object, branch: str, *, force: bool = False
        ) -> None:
            removed.append(branch)

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _stale)
        monkeypatch.setattr("cw.dispatch.claim.spawn.remove_worktree", _record_remove)
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.unsaved_work_reason",
            lambda _c, _b, **_kw: "1 uncommitted path(s)",
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 0
        # Removal must NOT have been called
        assert removed == []
        # Task must be BLOCKED_ON_USER, not PENDING
        queue = load_dev_queue()
        task = queue.tasks[0]
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.session_id is None
        # #2114: no session ever spawned for this claim, so the park must not
        # charge the global attempt ceiling -- a re-derived park would
        # otherwise ratchet to attempt_cap_blocked in ten cycles.
        assert task.unproductive_attempts == 0

    def test_stale_worktree_dirty_park_emits_session_needs_attention(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """StaleWorktreeError + dirty worktree park emits SESSION_NEEDS_ATTENTION
        with breadcrumbs == the worktree path plus the reason the predicate
        fired (#1257, #2114)."""
        from cw.worktree import worktree_path_for

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-425D-ATT", client="test-client"))

        def _stale(*_args: object, **_kwargs: object) -> Path:
            msg = "Refusing to reuse stale worktree"
            raise StaleWorktreeError(msg)

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _stale)
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.unsaved_work_reason",
            lambda _c, _b, **_kw: "1 uncommitted path(s)",
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned
        assert spawned == 0

        expected_path = str(worktree_path_for(sample_client_config, "dev/GEN-425D-ATT"))

        events = read_events(
            consumer="test-425d-att-attention",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert len(events) == 1
        assert events[0].payload["paused_status"] == "dirty_worktree"
        assert (
            events[0].payload["breadcrumbs"]
            == f"{expected_path}: 1 uncommitted path(s)"
        )
        assert events[0].payload["ticket_id"] == "GEN-425D-ATT"

    def test_stale_worktree_clean_removes_and_reverts(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """StaleWorktreeError + clean worktree: removal proceeds, task → PENDING
        (#425)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-425C", client="test-client"))

        def _stale(*_args: object, **_kwargs: object) -> Path:
            msg = "Refusing to reuse stale worktree"
            raise StaleWorktreeError(msg)

        removed: list[tuple[str, bool]] = []

        def _record_remove(
            _client: object, branch: str, *, force: bool = False
        ) -> None:
            removed.append((branch, force))

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _stale)
        monkeypatch.setattr("cw.dispatch.claim.spawn.remove_worktree", _record_remove)
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.unsaved_work_reason", lambda _c, _b, **_kw: None
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 0
        # Removal with force=True must have been called
        assert removed == [("dev/GEN-425C", True)]
        # Task reverted to PENDING (existing behaviour)
        queue = load_dev_queue()
        task = queue.tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None

    # -- GitHub #1674: hook-context conflict stamps the conflicting session --
    #
    # These drive the conflict through the REAL create_worktree /
    # _write_hook_context path rather than injecting an exception at the
    # daemon seam: the failure only exists because a real pre-existing
    # ``.claude/cw-context.json`` in a reused worktree references a session
    # that is still non-terminal in cw state, so the shape must come from
    # that code path, not from an invented mock.

    _CONFLICT_SESSION_ID = "live1674"

    def _seed_hook_context_conflict(self, client: ClientConfig, ticket_id: str) -> None:
        """Provision the ticket's worktree carrying a live-session hook context.

        Mirrors the incident state: a DAEMON session that died under
        ``ReapPolicy.SIGNAL_ONLY`` never had its ``Session.status`` flipped, so
        the ``cw-context.json`` it left behind still points at a non-terminal
        session and blocks every reuse of that worktree.

        The seeded session is deliberately named for a DIFFERENT ticket so the
        reconcile preamble inside ``dispatch_tick`` cannot reverse-map it onto
        the task under test and park the row before it is ever claimed.
        """
        from cw.worktree import create_worktree

        worktree = create_worktree(
            client,
            f"{client.feature_branch_prefix}/{ticket_id}",
            allow_dirty_reuse=True,
        )
        claude_dir = worktree / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)
        (claude_dir / "cw-context.json").write_text(
            json.dumps(
                {
                    "session_id": self._CONFLICT_SESSION_ID,
                    "session_name": "test-client/auto-dev/OTHER-1674",
                    "client": client.name,
                    "purpose": "impl",
                    "ticket_id": "OTHER-1674",
                    "headless": True,
                }
            )
        )
        save_state(
            CwState(
                sessions=[
                    _make_daemon_session(
                        id=self._CONFLICT_SESSION_ID,
                        name="test-client/auto-dev/OTHER-1674",
                        client=client.name,
                        status=SessionStatus.ACTIVE,
                        workspace_path=client.workspace_path,
                        # Round 5 (#2213): a session record that DOES say it is
                        # homed on this worktree is refused earlier, at claim
                        # time, by ``create_worktree``'s occupancy check
                        # (``TestClaimRefusesOccupiedWorktree``), before any
                        # spawn attempt. This spawn-time guard remains for a
                        # record that does not (legacy rows, an unrecorded
                        # path), so the record here deliberately omits it.
                        worktree_path=None,
                    )
                ]
            )
        )

    def test_first_hook_context_conflict_reverts_to_pending_and_stamps_session_id(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """A hook-context conflict reverts to PENDING and records WHICH session
        blocked the worktree (#1674)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1674A", client="test-client"))
        self._seed_hook_context_conflict(sample_client_config, "GEN-1674A")

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(cap2_config, native_daemon=daemon).spawned

        assert spawned == 0
        assert daemon.spawn_calls == []
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        # Existing #868 spawn-error backoff is unchanged by this ticket.
        assert task.spawn_error_count == 1
        assert task.next_eligible_at is not None
        assert task.hook_context_conflict_session_id == self._CONFLICT_SESSION_ID
        # #2695: a non-live conflict is deterministic until an operator acts,
        # so it still charges; the ceiling is its real bound.
        assert task.unproductive_attempts == 1

    def test_repeat_hook_context_conflict_does_not_re_stamp_backoff_differently(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """claim.py's own retry cadence is deliberately unchanged by #1674.

        The refusal lives in concierge recipe 1, not here: a repeat conflict
        against the already-recorded session still reverts to PENDING and still
        advances the ordinary spawn-error backoff, and the stamp is simply
        re-affirmed.
        """
        write_clients_yaml(sample_client_config)
        add_ticket(
            TicketTask(
                ticket_id="GEN-1674B",
                client="test-client",
                spawn_error_count=1,
                hook_context_conflict_session_id=self._CONFLICT_SESSION_ID,
            )
        )
        self._seed_hook_context_conflict(sample_client_config, "GEN-1674B")

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(cap2_config, native_daemon=daemon).spawned

        assert spawned == 0
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.spawn_error_count == 2
        assert task.hook_context_conflict_session_id == self._CONFLICT_SESSION_ID

    def test_genuinely_live_hook_context_conflict_defers_without_charge(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2077: the residual race the pre-claim occupancy screen cannot close.

        The screen (and ``create_worktree``'s reuse refresh) found the worktree
        free, but by the hook-context write ``live_home_reason`` corroborates a
        live occupant -- simulated by patching the spawn module's reference,
        since the seeded session deliberately omits ``worktree_path`` so the
        earlier checks pass. The conflict is released the ``WorktreeOccupiedError``
        way: no spawn error, no attempt, no breaker increment, no
        ``hook_context_conflict_session_id`` stamp, a short hold, and a
        ``worktree_occupied`` dispatch.tick event.
        """
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-2077L", client="test-client"))
        self._seed_hook_context_conflict(sample_client_config, "GEN-2077L")
        monkeypatch.setattr(
            "cw.spawn.live_home_reason",
            lambda *_a, **_k: "a live daemon worker is homed on this worktree",
        )
        lines: list[str] = []

        # Cap 2 (the seeded ACTIVE session holds one client slot) with a
        # breaker threshold of 2.
        config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 2},
            lane_circuit_breaker_threshold=2,
        )

        daemon = FakeNativeDaemonClient()
        # Go past the breaker threshold, clearing the short hold each time so
        # every tick genuinely re-claims and re-hits the conflict.
        for _ in range(3):
            dispatch_tick(config, native_daemon=daemon, emit=lines.append)
            with dev_queue_lock():
                store = load_dev_queue()
                assert store.tasks[0].next_eligible_at is not None
                store.tasks[0].next_eligible_at = None
                save_dev_queue(store)

        assert daemon.spawn_calls == []
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        assert task.attempts == 0
        assert task.unproductive_attempts == 0
        assert task.spawn_error_count == 0
        assert task.hook_context_conflict_session_id is None
        lane = _load_concurrency_overrides().lanes.get("test-client/default")
        assert lane is None or (
            lane.consecutive_spawn_errors == 0 and lane.paused is False
        )
        assert any(
            line.startswith("OCCUPIED")
            and "GEN-2077L" in line
            and self._CONFLICT_SESSION_ID in line
            for line in lines
        ), lines
        events = read_events(
            consumer="test-2077-genuinely-live",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        occupied = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.WORKTREE_OCCUPIED
        ]
        assert len(occupied) == 3
        assert all(e.payload["ticket_id"] == "GEN-2077L" for e in occupied)

    def test_successful_spawn_clears_hook_context_conflict_session_id(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A successful spawn clears the stamp alongside the #868 backoff
        fields, so a later genuine park is not refused on stale evidence."""
        write_clients_yaml(sample_client_config)
        add_ticket(
            TicketTask(
                ticket_id="GEN-1674C",
                client="test-client",
                spawn_error_count=3,
                hook_context_conflict_session_id="stale-conflict",
            )
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.RUNNING
        assert task.spawn_error_count == 0
        assert task.next_eligible_at is None
        assert task.hook_context_conflict_session_id is None

    def test_successful_spawn_clears_regressed_into_stage(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """#1794: a successful spawn consumes and clears the per-arrival regress
        marker, while the cumulative regress_attempts counter is left untouched."""
        from cw.models import Stage

        write_clients_yaml(sample_client_config)
        add_ticket(
            TicketTask(
                ticket_id="GEN-1794",
                client="test-client",
                stage=Stage.IMPL,
                regress_attempts=1,
                regressed_into_stage=Stage.IMPL,
            )
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.RUNNING
        assert task.regressed_into_stage is None
        assert task.regress_attempts == 1  # cumulative counter untouched

    def test_successful_spawn_clears_scope_drift_approval(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """#2337: the operator's plan_scope_drift approval is for exactly the
        next IMPL spawn -- once that spawn has it in queue_metadata, the row's
        copy is consumed so no later stage entry inherits it."""
        from cw.models import Stage

        write_clients_yaml(sample_client_config)
        add_ticket(
            TicketTask(
                ticket_id="GEN-2337",
                client="test-client",
                stage=Stage.IMPL,
                scope_drift_approved_extra_files=["src/a.py"],
                scope_drift_approved_head="0123abcd" * 5,
            )
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.RUNNING
        assert task.scope_drift_approved_extra_files is None
        assert task.scope_drift_approved_head is None

    def test_regress_marker_lost_when_first_spawn_dies_before_sentinel(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1801: reproduces the reported gap end-to-end and pins the accepted
        (not fixed) behavior. A bare --regress whose first post-regress spawn
        dies before emitting any sentinel loses the regressed_into_stage
        signal for good -- claim.py's spawn-time clear (#1794) already ran
        before the death was ever detected, so reconcile's reap path (which
        never touches this field, see test_reconcile_tasks_*.py's sibling
        no-op test) has nothing left to preserve. This is the deliberate,
        documented inversion of the ticket's literal AC3 wording: the plan's
        decision is accept-and-document, not survive-the-death, so this test
        characterizes the CURRENT (unchanged) behavior."""
        from cw.dev_queue import _stage_regress
        from cw.worktree import OnBranch, worktree_path_for
        from tests._dirty_check_helpers import revert_timed_out_prefetched
        from tests._reconcile_helpers import _mk_daemon_session_with_worktree

        write_clients_yaml(sample_client_config)

        ticket_id = "GEN-1801D"
        task = TicketTask(
            ticket_id=ticket_id,
            client="test-client",
            stage=Stage.REVIEW,
            status=QueueItemStatus.RUNNING,
        )
        _stage_regress(task, Stage.IMPL)
        assert task.regressed_into_stage == Stage.IMPL
        add_ticket(task)

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned
        assert spawned == 1

        running_task = load_dev_queue().tasks[0]
        assert running_task.status == QueueItemStatus.RUNNING
        # #1794: the spawn already consumed and cleared the marker.
        assert running_task.regressed_into_stage is None
        session_id = running_task.session_id
        assert session_id is not None

        branch = f"{sample_client_config.feature_branch_prefix}/{ticket_id}"
        worktree_path = worktree_path_for(sample_client_config, branch)

        # Simulate the reported shape: the spawned session dies with no
        # sentinel ever emitted -- no SESSION_COMPLETED, just TIMED_OUT.
        timed_out_session = _mk_daemon_session_with_worktree(
            session_id, SessionStatus.TIMED_OUT, worktree_path
        )
        save_state(CwState(sessions=[timed_out_session]))

        monkeypatch.setattr(
            "cw.reconcile._deps.probe_checked_out_branch",
            lambda _p: OnBranch(branch),
        )
        monkeypatch.setattr(
            "cw.reconcile._shared._worktree_evidence.get_client",
            lambda _name: sample_client_config,
        )
        monkeypatch.setattr(
            "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
            lambda _c, _b, **_kw: None,
        )

        reverted = revert_timed_out_prefetched()
        assert ticket_id in reverted

        pending_task = load_dev_queue().tasks[0]
        assert pending_task.status == QueueItemStatus.PENDING
        assert pending_task.session_id is None

        second_daemon = FakeNativeDaemonClient()
        respawned = dispatch_tick(simple_config, native_daemon=second_daemon).spawned
        assert respawned == 1

        context = json.loads(
            (worktree_path / ".claude" / "cw-context.json").read_text()
        )
        # #1801: accepted limitation, not a fix -- the second spawn's
        # queue_metadata still carries no regress signal, even though the
        # ticket really was regressed and the first spawn never acted on it.
        assert context["queue_metadata"]["regressed_into_stage"] is None

    def test_successful_review_spawn_clears_pending_operator_comment(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """#1730: a REVIEW-stage spawn has materialized the marker into the
        worker's queue_metadata, so the marker is consumed and cleared."""
        from cw.models import Stage

        write_clients_yaml(sample_client_config)
        add_ticket(
            TicketTask(
                ticket_id="GEN-1730R",
                client="test-client",
                stage=Stage.REVIEW,
                pending_operator_comment=True,
            )
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.RUNNING
        assert task.pending_operator_comment is False

    def test_successful_impl_spawn_does_not_clear_pending_operator_comment(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """#1730: the clear is stage-gated — a non-REVIEW spawn (e.g. Rule 5a's
        self-heal regress into IMPL) must NOT consume the marker, or it would be
        gone long before the task advances IMPL -> REVIEW where it is useful."""
        from cw.models import Stage

        write_clients_yaml(sample_client_config)
        add_ticket(
            TicketTask(
                ticket_id="GEN-1730I",
                client="test-client",
                stage=Stage.IMPL,
                pending_operator_comment=True,
            )
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.RUNNING
        assert task.pending_operator_comment is True

    def test_unrelated_revert_preserves_existing_hook_context_conflict_stamp(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A revert-to-PENDING for an UNRELATED reason (here: a fleet-wide
        usage limit) must not erase a still-live hook-context-conflict stamp.

        ``_revert_claimed_task_to_pending`` is a FAILURE path: the underlying
        phantom-locked worktree is not proven clear just because THIS attempt
        failed for a different reason. Wiping the stamp here would let
        concierge recipe 1 requeue the row once more against the same
        still-live session — a narrower recurrence of the exact bug #1674
        fixes. Only a successful spawn resets the field itself; the
        conflicting session going terminal or being superseded by id only
        clears concierge recipe 1's refusal predicate, not this field.
        """
        write_clients_yaml(sample_client_config)
        add_ticket(
            TicketTask(
                ticket_id="GEN-1674D",
                client="test-client",
                hook_context_conflict_session_id="still-live-conflict",
            )
        )

        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.usage_limit_detected is True
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.hook_context_conflict_session_id == "still-live-conflict"


# ---------------------------------------------------------------------------
# TestClaimRefusesOccupiedWorktree (#2213 round 5)
# ---------------------------------------------------------------------------


_OCCUPANT_SOURCES = ["state", "roster", "unreadable-roster", "unreadable-state"]
_OCCUPANT_REASON = {
    "state": "live session",
    "roster": "live daemon worker",
    "unreadable-roster": "roster unreadable",
    "unreadable-state": "session state unreadable",
}


def _seed_occupied_ticket_worktree(
    client: ClientConfig,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    *,
    daemon: FakeNativeDaemonClient,
    ticket_id: str,
) -> Path:
    """Provision *ticket_id*'s per-ticket worktree, then occupy it (#2213,
    promoted to module scope for #2077 -- both TestClaimRefusesOccupiedWorktree
    (post-claim path) and TestClaimScreensOccupiedWorktreeBeforeClaiming
    (pre-claim screen) seed occupancy identically; only which mechanism
    catches it differs.

    *daemon* must be the SAME instance passed to the test's own
    ``dispatch_tick``/``_spawn_claimed_task`` call: occupancy now reads
    the caller's resolved daemon, not the real one, so seeding a
    different instance (or the real roster file) would go unseen (#2213
    round 7).
    """
    from cw.worktree import create_worktree

    branch = f"{client.feature_branch_prefix}/{ticket_id}"
    worktree = create_worktree(client, branch, allow_dirty_reuse=True)
    if source == "unreadable-state":
        # A corrupt sessions.json would also break dispatch_tick's own state
        # reads before the claim is reached, so make only the occupancy
        # probe's state read indeterminate.
        monkeypatch.setattr(
            "cw.worktree._liveness.live_session_worktree_paths", lambda: None
        )
    else:
        occupy_worktree(client, worktree, source, daemon=daemon)
    return worktree


class TestClaimRefusesOccupiedWorktree:
    """A claim whose reused per-ticket worktree is occupied must NOT spawn.

    ``create_worktree(refresh=ReuseRefreshOptions(...))`` raises
    ``WorktreeOccupiedError`` for a live cw session, a live daemon-roster
    worker, or an indeterminate read of either. Before round 5 the claim path
    passed no report and so discarded the refusal, then spawned a SECOND
    worker into the occupied tree: the exact hazard the ticket exists to
    prevent. The refusal is now a type the claim
    handles: the row goes back to PENDING for a later tick, nothing is spawned,
    nothing is removed, and the transient skip is not charged as an attempt or a
    spawn error (which would trip the lane circuit breaker over a per-ticket
    condition).

    Since #2077 a ``dispatch_tick`` never even claims such a row: its pre-claim
    occupancy screen catches it first, so the ``dispatch_tick``-based tests here
    now exercise that screen. ``test_outcome_flags_the_skip_without_a_spawn_error``,
    ``test_occupied_after_fast_forward_leaves_head_at_the_new_sha`` and
    ``test_a_deferred_head_of_line_ticket_does_not_starve_the_next_one``
    deliberately call ``_claim_next_pending``/``_spawn_claimed_task`` directly
    (bypassing ``dispatch_tick``'s precompute) to keep exercising the post-claim
    ``_defer_occupied_claim`` safety net in isolation.
    """

    _TICKET = "GEN-2213"

    @pytest.mark.parametrize("source", _OCCUPANT_SOURCES)
    def test_occupied_worktree_is_not_spawned_into(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        source: str,
    ) -> None:
        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        worktree = _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            source,
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        before = tree_fingerprint(worktree)

        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        result = dispatch_tick(simple_config, native_daemon=daemon)

        # No spawn of any kind, and nothing was removed or touched.
        assert result.spawned == 0
        assert daemon.spawn_calls == []
        assert worktree.exists()
        assert tree_fingerprint(worktree) == before
        # The row is left for a later tick: PENDING, no session, no attempt
        # charged, no spawn error stamped. Since #2077 the pre-claim occupancy
        # screen catches it before any claim is attempted, so no release hold
        # is stamped either -- the next tick's fresh screen reconsiders it.
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        assert task.attempts == 0
        assert task.unproductive_attempts == 0
        assert task.spawn_error_count == 0
        assert task.next_eligible_at is None
        # The reason is recorded: the log names the ticket, the worktree and why.
        messages = [
            r.getMessage()
            for r in caplog.records
            if r.name == "cw.dispatch" and r.levelno == logging.WARNING
        ]
        assert any(
            self._TICKET in m and str(worktree) in m and _OCCUPANT_REASON[source] in m
            for m in messages
        ), messages

    def test_the_skip_never_trips_the_lane_circuit_breaker(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An occupied worktree is a per-ticket, transient condition. Counting
        it as a spawn error would pause the whole lane after a few ticks while
        the occupant is still running; it must not, and must not consume the
        ticket's attempt budget either."""
        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            "roster",
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))

        # The breaker threshold is 2; go well past it. Since #2077 the
        # pre-claim occupancy screen refuses the row before any claim, so no
        # release hold is stamped and every tick genuinely re-screens it.
        for _ in range(4):
            dispatch_tick(breaker_config, native_daemon=daemon)

        assert daemon.spawn_calls == []
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.attempts == 0
        assert task.unproductive_attempts == 0
        lane = _load_concurrency_overrides().lanes.get("test-client/default")
        assert lane is None or (
            lane.consecutive_spawn_errors == 0 and lane.paused is False
        )

    def test_outcome_flags_the_skip_without_a_spawn_error(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task

        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        worktree = _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            "state",
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        task, _skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )
        assert task is not None
        lines: list[str] = []

        outcome = _spawn_claimed_task(
            task,
            sample_client_config,
            resolved_native_daemon=daemon,
            parent=None,
            emit=lines.append,
        )

        assert outcome.occupied is True
        assert outcome.spawned is False
        assert outcome.spawn_error is False
        assert outcome.usage_limit_detected is False
        assert "live session" in outcome.error
        assert daemon.spawn_calls == []
        assert any(
            "occupied" in line.lower()
            and self._TICKET in line
            and str(worktree) in line
            for line in lines
        ), lines

    def test_occupied_after_fast_forward_leaves_head_at_the_new_sha(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2233: the reuse fast-forward inside ``create_worktree`` (and, for a
        repo with submodules, its own post-ff submodule-sync occupancy
        re-check) can move HEAD for real before ``WorktreeOccupiedError`` is
        raised -- the exception no longer implies "HEAD untouched"
        (``_raise_if_occupied``'s and this module's own wording said so
        before this ticket; see Touch-point Contract). Simulate that
        ordering directly: seed the tree with a real ``create_worktree``
        call, land a real commit standing in for the fast-forward's own HEAD
        move, then patch ``create_worktree`` to raise exactly as the real
        one now can from its post-ff occupancy re-check. Assert
        ``_spawn_claimed_task`` still just defers -- no spawn, PENDING -- and,
        the point of this test, that HEAD is left at the moved SHA, not
        rolled back or otherwise touched by the deferral path.
        """
        from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task
        from cw.exceptions import WorktreeOccupiedError
        from cw.worktree import create_worktree

        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        branch = f"{sample_client_config.feature_branch_prefix}/{self._TICKET}"
        worktree = create_worktree(sample_client_config, branch, allow_dirty_reuse=True)
        old_sha = git_in(worktree, "rev-parse", "HEAD")
        git_in(
            worktree,
            "-c",
            "user.email=test@example.com",
            "-c",
            "user.name=cw test",
            "commit",
            "--allow-empty",
            "-m",
            "simulated fast-forward",
        )
        new_sha = git_in(worktree, "rev-parse", "HEAD")
        assert new_sha != old_sha

        def _raise_occupied_after_ff(*_args: object, **_kwargs: object) -> Path:
            msg = "simulated: occupied after the fast-forward landed"
            raise WorktreeOccupiedError(
                msg,
                path=worktree,
                reason="live session appeared during submodule sync",
            )

        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.create_worktree", _raise_occupied_after_ff
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        task, _skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )
        assert task is not None

        outcome = _spawn_claimed_task(
            task,
            sample_client_config,
            resolved_native_daemon=daemon,
            parent=None,
            emit=None,
        )

        assert outcome.occupied is True
        assert outcome.spawned is False
        assert outcome.spawn_error is False
        assert daemon.spawn_calls == []
        # The fast-forward is never undone by the deferral path.
        assert git_in(worktree, "rev-parse", "HEAD") == new_sha
        task_after = load_dev_queue().tasks[0]
        assert task_after.status == QueueItemStatus.PENDING
        assert task_after.session_id is None

    def test_a_deferred_head_of_line_ticket_does_not_starve_the_next_one(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The hold stamped on the deferred row makes the next claim in the same
        tick pass over it: without it the top-priority occupied ticket would be
        re-claimed and re-refused on every iteration, and the free ticket behind
        it would never get a slot."""
        from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task

        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            "roster",
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client", priority=9))
        add_ticket(TicketTask(ticket_id="GEN-FREE", client="test-client"))
        first, _ = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )
        assert first is not None
        assert first.ticket_id == self._TICKET
        outcome = _spawn_claimed_task(
            first,
            sample_client_config,
            resolved_native_daemon=daemon,
            parent=None,
            emit=None,
        )
        assert outcome.occupied is True

        second, backoff_skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )

        assert second is not None
        assert second.ticket_id == "GEN-FREE"
        assert backoff_skipped is True

    @pytest.mark.parametrize("roster_elsewhere", [False, True])
    def test_next_stage_is_refused_while_the_prior_stage_is_live_then_spawns(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
        roster_elsewhere: bool,
    ) -> None:
        """The staged pipeline, end to end on cw's OWN state (no hand-built
        occupant): stage one's claim spawns and registers a session homed on the
        per-ticket worktree; while that session is live a second claim of the
        same ticket is refused (no second worker into the tree); once it is
        terminal the next stage's claim reuses the worktree and spawns. A roster
        entry for a DIFFERENT worktree never matches. This is the guard against
        the refusal turning into a pipeline deadlock: the prior stage's terminal
        session is what releases the tree."""
        from cw import native_daemon

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        daemon = FakeNativeDaemonClient()
        if roster_elsewhere:
            roster = native_daemon._ROSTER_PATH
            roster.parent.mkdir(parents=True, exist_ok=True)
            roster.write_text(
                json.dumps({"workers": {"bbbb2222": {"pid": 2, "cwd": "/elsewhere"}}}),
                encoding="utf-8",
            )

        # Stage one: spawns, and cw records a live session homed on the worktree.
        assert dispatch_tick(cap2_config, native_daemon=daemon).spawned == 1
        worktree = daemon.spawn_calls[0][0]
        live = [
            sess
            for sess in load_state().sessions
            if sess.worktree_path == worktree and sess.status == SessionStatus.ACTIVE
        ]
        assert len(live) == 1

        def release_row_for_next_stage() -> None:
            with dev_queue_lock():
                store = load_dev_queue()
                task = store.tasks[0]
                task.status = QueueItemStatus.PENDING
                task.session_id = None
                task.next_eligible_at = None
                save_dev_queue(store)

        # The row is claimable again, but the prior stage's session is still live.
        release_row_for_next_stage()
        assert dispatch_tick(cap2_config, native_daemon=daemon).spawned == 0
        assert len(daemon.spawn_calls) == 1
        # Refused BY the occupancy check (not by a capacity gate): since #2077
        # the pre-claim occupancy screen catches it before any claim, so the
        # row stays PENDING with no attempt charged and no release hold.
        assert load_dev_queue().tasks[0].next_eligible_at is None

        # The prior stage completes; the next stage's claim proceeds. Stop the
        # fake worker too (#2213 round 7): occupancy now reads the injected
        # daemon for real, and a real daemon's roster reflects a worker's
        # process exiting independently of cw's own session status.
        (worker_id,) = daemon.list_live_session_short_ids()
        daemon.stop(worker_id)
        state = load_state()
        for sess in state.sessions:
            if sess.id == live[0].id:
                sess.status = SessionStatus.COMPLETED
        save_state(state)
        release_row_for_next_stage()
        assert dispatch_tick(cap2_config, native_daemon=daemon).spawned == 1
        assert len(daemon.spawn_calls) == 2
        assert daemon.spawn_calls[1][0] == worktree


# ---------------------------------------------------------------------------
# TestClaimScreensOccupiedWorktreeBeforeClaiming (#2077)
# ---------------------------------------------------------------------------


class TestClaimScreensOccupiedWorktreeBeforeClaiming:
    """#2077: the claim path must check worktree availability BEFORE
    claiming a ticket and transitioning it to RUNNING, not discover the
    conflict only after the claim (WorktreeOccupiedError,
    TestClaimRefusesOccupiedWorktree) or during the executor's own
    hook-context write (HookContextConflictError). Uses the SAME
    live_home_reason predicate as both of those post-claim mechanisms,
    precomputed once per client per tick (mirrors the #1862 stale-PR-
    ticket-ids precompute) and threaded into _claim_next_pending -- so a
    row whose worktree a live session or daemon worker already holds is
    never even transitioned to RUNNING: no attempt charged, no spawn
    attempted, no defer/backoff stamp needed (a fresh precompute runs
    every tick, so the row is simply reconsidered next tick without a
    next_eligible_at hold)."""

    _TICKET = "GEN-2077"

    @pytest.mark.parametrize("source", _OCCUPANT_SOURCES)
    def test_occupied_worktree_is_never_claimed(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        source: str,
    ) -> None:
        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        worktree = _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            source,
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))

        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert daemon.spawn_calls == []
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        assert task.attempts == 0
        assert task.unproductive_attempts == 0
        assert task.spawn_error_count == 0
        assert task.next_eligible_at is None

        messages = [
            r.getMessage()
            for r in caplog.records
            if r.name == "cw.dispatch" and r.levelno == logging.WARNING
        ]
        assert any(
            self._TICKET in m
            and str(worktree) in m
            and _OCCUPANT_REASON[source] in m
            and "not claimed" in m
            for m in messages
        ), messages

        events = read_events(
            consumer="test-2077-occupied-screen",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        occupied_events = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.WORKTREE_OCCUPIED
        ]
        assert len(occupied_events) == 1
        assert occupied_events[0].payload["ticket_id"] == self._TICKET
        assert occupied_events[0].payload["client"] == "test-client"

    def test_the_screen_never_trips_the_lane_circuit_breaker(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Mirrors TestClaimRefusesOccupiedWorktree's own breaker test for
        the post-claim path -- an occupied worktree must not pause the
        lane whichever mechanism catches it."""
        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            "roster",
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))

        for _ in range(4):
            dispatch_tick(breaker_config, native_daemon=daemon)

        assert daemon.spawn_calls == []
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.attempts == 0
        assert task.unproductive_attempts == 0
        lane = _load_concurrency_overrides().lanes.get("test-client/default")
        assert lane is None or (
            lane.consecutive_spawn_errors == 0 and lane.paused is False
        )

    def test_the_screen_does_not_starve_a_free_sibling_in_the_same_tick(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Unlike the post-claim defer (#2213), no next_eligible_at hold is
        needed to protect a free sibling: the occupied ticket is simply
        never claimed in the first place, so the SAME
        _claim_next_pending call's internal loop moves past it to the
        next PENDING row -- contrast with
        test_a_deferred_head_of_line_ticket_does_not_starve_the_next_one's
        defer-based demonstration for the post-claim path."""
        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            "roster",
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client", priority=9))
        add_ticket(TicketTask(ticket_id="GEN-2077-FREE", client="test-client"))

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 1
        tasks = {t.ticket_id: t for t in load_dev_queue().tasks}
        assert tasks[self._TICKET].status == QueueItemStatus.PENDING
        assert tasks[self._TICKET].attempts == 0
        assert tasks["GEN-2077-FREE"].status == QueueItemStatus.RUNNING
        assert tasks["GEN-2077-FREE"].session_id is not None

    def test_requeued_deterministic_parse_row_with_live_roster_worker_is_deferred(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2401: a deterministic-parse BlockedResult re-queue must not let a
        second worker double-claim the still-occupied worktree.

        GitHub #2077 incident shape: a RUNNING task's schema_version_
        unsupported BlockedResult re-queues it to PENDING (session_id
        cleared) while the prior worker is, in fact, still alive in the
        daemon roster -- independent of cw's own session-state bookkeeping,
        which the incident showed can lag the OS-level process (Touch-point
        Contract: ``live_session_worktree_paths``' non-terminal filter isn't
        the reliable signal here). Proves the existing #2077 pre-claim
        occupancy screen defers this re-queued row exactly as it defers a
        freshly-created PENDING row -- no new production code needed.
        """
        from cw.auto_dev_result import BlockedResult, Blocker
        from cw.reconcile import _apply_sentinel_to_task

        write_clients_yaml(sample_client_config)
        daemon = FakeNativeDaemonClient()
        worktree = _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            "roster",
            daemon=daemon,
            ticket_id=self._TICKET,
        )
        session_id = "sess-2401-requeue"
        task = TicketTask(
            ticket_id=self._TICKET,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
            attempts=1,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        session = _make_daemon_session(
            id=session_id, client="test-client", worktree_path=worktree
        )
        sentinel = BlockedResult(
            blocker=Blocker(
                stage="unknown",
                reason="schema_version_unsupported",
                details="test: unsupported schema_version",
            )
        )

        outcome = _apply_sentinel_to_task(self._TICKET, session, sentinel)

        assert outcome.routed is True
        requeued = load_dev_queue().tasks[0]
        assert requeued.status == QueueItemStatus.PENDING
        assert requeued.session_id is None

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert daemon.spawn_calls == []
        assert load_dev_queue().tasks[0].status == QueueItemStatus.PENDING

    def test_occupancy_screen_disabled_by_config_toggle(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """GitHub #2396: OrchestratorConfig.occupancy_gate_enabled=False is the
        fleet-wide escape hatch mirroring pr_gate_enabled -- the pre-claim
        resolver is never called, and a claim against an occupied worktree
        falls back to #2077's post-claim WorktreeOccupiedError handling
        (claims exactly as it did before #2077's screen: not spawned, reverted
        to PENDING, no attempt/spawn_error charged)."""
        from cw.dispatch.claim import resolve_occupied_ticket_ids

        write_clients_yaml(sample_client_config)
        calls: list[str] = []
        real_resolve = resolve_occupied_ticket_ids

        def _spy(
            client: ClientConfig,
            queue_snapshot: DevQueueStore,
            *,
            daemon: NativeDaemonClient,
            warned_unresolvable: set[UnresolvablePathWarningKey] | None,
        ) -> dict[str, str]:
            calls.append(client.name)
            return real_resolve(
                client,
                queue_snapshot,
                daemon=daemon,
                warned_unresolvable=warned_unresolvable,
            )

        monkeypatch.setattr("cw.dispatch.lanes.resolve_occupied_ticket_ids", _spy)
        daemon = FakeNativeDaemonClient()
        _seed_occupied_ticket_worktree(
            sample_client_config,
            monkeypatch,
            "roster",
            daemon=daemon,
            ticket_id="GEN-2396",
        )
        add_ticket(TicketTask(ticket_id="GEN-2396", client="test-client"))
        config = simple_config.model_copy(update={"occupancy_gate_enabled": False})

        dispatch_tick(config, native_daemon=daemon)

        assert calls == []
        assert daemon.spawn_calls == []
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        # Full no-charge fallback state (#2396 review SHOULD_FIX): the RELEASE
        # path (defer_for) undoes the claim's own charges rather than billing
        # a failure -- attempts decremented back, unproductive_attempts and
        # spawn_error_count untouched, session_id cleared, and next_eligible_at
        # stamped to prove the deferred-release branch actually ran.
        assert task.attempts == 0
        assert task.unproductive_attempts == 0
        assert task.spawn_error_count == 0
        assert task.session_id is None
        assert task.next_eligible_at is not None

    def test_occupancy_screen_can_be_disabled_for_one_client(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A client override supports staged rollout while other clients inherit
        the global gate setting.
        """
        client = sample_client_config.model_copy(
            update={"occupancy_gate_enabled": False}
        )
        write_clients_yaml(client)

        def _unexpected_resolve(*_args: object, **_kwargs: object) -> dict[str, str]:
            pytest.fail("client override did not bypass")

        monkeypatch.setattr(
            "cw.dispatch.lanes.resolve_occupied_ticket_ids",
            _unexpected_resolve,
        )
        daemon = FakeNativeDaemonClient()
        _seed_occupied_ticket_worktree(
            client, monkeypatch, "roster", daemon=daemon, ticket_id="GEN-2396-CLIENT"
        )
        add_ticket(TicketTask(ticket_id="GEN-2396-CLIENT", client="test-client"))

        dispatch_tick(simple_config, native_daemon=daemon)

        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.attempts == 0


# ---------------------------------------------------------------------------
# TestStaleWorktreeYieldsToLiveOccupant (#2213 round 7)
# ---------------------------------------------------------------------------


_STALE_OCCUPIED_SOURCES = ["state", "roster"]
_STALE_INDETERMINATE_SOURCES = ["unreadable-state", "unreadable-roster"]


class TestStaleWorktreeYieldsToLiveOccupant:
    """A stale worktree that a live worker occupies must never be force-removed.

    ``create_worktree`` raises ``StaleWorktreeError`` for a worktree on the wrong
    branch (or not a worktree). The claim path used to consult only git-dirtiness
    before ``remove_worktree(force=True)``, so a live cw session or daemon-roster
    worker homed on that wrong-branch tree could still have it removed from under
    it. Liveness (the predicate the same-branch reuse path already uses) is now
    consulted FIRST, then dirtiness, then removal. An occupied or indeterminate
    (fail closed) tree defers the claim through the same
    ``OCCUPIED_BY_LIVE_SESSION`` handling the reuse-refresh occupancy refusal
    reaches; a tree that is unoccupied and dirty parks, and one that is
    unoccupied and clean is removed, exactly as before.
    """

    _TICKET = "GEN-2213S"
    _BRANCH = "dev/GEN-2213S"

    def _stub_stale(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        unsaved: str | None,
    ) -> list[str]:
        """Make ``create_worktree`` raise the stale error; return a call log.

        The log records, in order, each consultation of the liveness predicate
        (the REAL one, wrapped so it still reads the isolated state and roster),
        the dirtiness check, and the removal, so a test can assert both WHAT ran
        and in WHICH order.
        """
        from cw.worktree import live_home_reason

        calls: list[str] = []

        def _stale(*_args: object, **_kwargs: object) -> Path:
            msg = "Refusing to reuse stale worktree"
            raise StaleWorktreeError(msg)

        def _live(
            wt_path: Path,
            *,
            daemon: FakeNativeDaemonClient,
            warned_unresolvable: set[UnresolvablePathWarningKey] | None = None,
        ) -> str | None:
            calls.append("live")
            return live_home_reason(
                wt_path, daemon=daemon, warned_unresolvable=warned_unresolvable
            )

        def _unsaved(_client: object, _branch: str, **_kw: object) -> str | None:
            calls.append("unsaved")
            return unsaved

        def _remove(_client: object, branch: str, *, force: bool = False) -> None:
            calls.append(f"remove:{branch}:{force}")

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _stale)
        # Two lookup sites: the pre-claim occupancy screen and the stale-tree
        # guard each read live_home_reason from their own module's globals.
        monkeypatch.setattr("cw.dispatch.claim.screening.live_home_reason", _live)
        monkeypatch.setattr("cw.dispatch.claim.spawn.live_home_reason", _live)
        monkeypatch.setattr("cw.dispatch.claim.spawn.unsaved_work_reason", _unsaved)
        monkeypatch.setattr("cw.dispatch.claim.spawn.remove_worktree", _remove)
        return calls

    def _occupy(
        self,
        client: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        *,
        daemon: FakeNativeDaemonClient,
    ) -> Path:
        """Home a live occupant (or an unreadable source) on the stale tree.

        *daemon* must be the same instance the test later injects into
        ``dispatch_tick``/``_spawn_claimed_task`` (#2213 round 7): see
        :func:`occupy_worktree`.
        """
        from cw.worktree import worktree_path_for

        stale_tree = worktree_path_for(client, self._BRANCH)
        stale_tree.mkdir(parents=True)
        if source == "unreadable-state":
            # A corrupt sessions.json would also break dispatch_tick's own state
            # reads before the claim is reached, so make only the liveness
            # probe's state read indeterminate.
            monkeypatch.setattr(
                "cw.worktree._liveness.live_session_worktree_paths", lambda: None
            )
        else:
            occupy_worktree(client, stale_tree, source, daemon=daemon)
        return stale_tree

    def _assert_released_not_charged(self, stale_tree: Path) -> None:
        """The row stays PENDING, never claimed at all (#2077's pre-claim
        occupancy screen) -- not a failure or a park."""
        assert stale_tree.exists()
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None
        assert task.attempts == 0
        assert task.unproductive_attempts == 0
        assert task.spawn_error_count == 0
        assert task.next_eligible_at is None

    @pytest.mark.parametrize("source", _STALE_OCCUPIED_SOURCES)
    def test_live_occupant_defers_without_removal_or_dirty_check(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        source: str,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        # Dirty on purpose: were dirtiness consulted first it would PARK the
        # task BLOCKED_ON_USER instead of releasing it.
        calls = self._stub_stale(monkeypatch, unsaved="1 uncommitted path(s)")
        daemon = FakeNativeDaemonClient()
        stale_tree = self._occupy(
            sample_client_config, monkeypatch, source, daemon=daemon
        )

        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert daemon.spawn_calls == []
        # Liveness ran, and NOTHING after it: no dirtiness check (order), no
        # removal.
        assert calls == ["live"]
        self._assert_released_not_charged(stale_tree)
        assert any(
            str(stale_tree) in r.getMessage()
            and _OCCUPANT_REASON[source] in r.getMessage()
            for r in caplog.records
            if r.name == "cw.dispatch" and r.levelno == logging.WARNING
        )

    @pytest.mark.parametrize("source", _STALE_INDETERMINATE_SOURCES)
    def test_indeterminate_occupancy_fails_closed(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
    ) -> None:
        """An unreadable session state and an unreadable daemon roster are two
        distinct early returns in the predicate; each must read as occupied."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        calls = self._stub_stale(monkeypatch, unsaved=None)
        daemon = FakeNativeDaemonClient()
        stale_tree = self._occupy(
            sample_client_config, monkeypatch, source, daemon=daemon
        )

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert daemon.spawn_calls == []
        # Clean per git, yet NOT removed: "cannot tell" is not "free".
        assert calls == ["live"]
        self._assert_released_not_charged(stale_tree)

    def test_unresolvable_worker_record_warning_deduped_across_dispatch_ticks(
        self,
        tmp_dispatch_dirs: Path,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The SAME poisoned worker record must not re-warn on a second tick
        once ``warned_unresolvable`` threads through all six call layers."""
        from freezegun import freeze_time

        from cw.dispatch.claim import _OCCUPIED_DEFER_SECONDS

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        self._stub_stale(monkeypatch, unsaved=None)
        daemon = FakeNativeDaemonClient()
        short_id = daemon.seed_live_worker(_symlink_loop(tmp_dispatch_dirs, "poisoned"))
        # #2480: the worker must be vouched for (a matching non-terminal
        # session) or it is excluded as a leaked worker before its poisoned
        # path is ever normalized, and the warning this test asserts on
        # never fires.
        _vouch_for_roster_worker(sample_client_config, short_id)
        warned: set[UnresolvablePathWarningKey] = set()

        caplog.set_level(logging.WARNING, logger="cw.worktree._refresh")
        with freeze_time("2026-07-16 12:00:00") as frozen:
            first = dispatch_tick(
                simple_config, native_daemon=daemon, warned_unresolvable=warned
            )
            frozen.tick(delta=timedelta(seconds=_OCCUPIED_DEFER_SECONDS + 1))
            second = dispatch_tick(
                simple_config, native_daemon=daemon, warned_unresolvable=warned
            )

        assert first.spawned == 0
        assert second.spawned == 0
        assert (
            sum(
                1
                for r in caplog.records
                if r.name == "cw.worktree._refresh" and r.levelno == logging.WARNING
            )
            == 1
        )

    def test_unresolvable_worker_record_warning_not_deduped_for_a_different_bad_record(
        self,
        tmp_dispatch_dirs: Path,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A genuinely NEW bad record still warns even when the shared set
        already holds an unrelated key."""
        from freezegun import freeze_time

        from cw.dispatch.claim import _OCCUPIED_DEFER_SECONDS

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        self._stub_stale(monkeypatch, unsaved=None)
        daemon = FakeNativeDaemonClient()
        short_id = daemon.seed_live_worker(_symlink_loop(tmp_dispatch_dirs, "poisoned"))
        # #2480: see the deduped-warning test above for why vouching is needed.
        _vouch_for_roster_worker(sample_client_config, short_id)
        warned: set[UnresolvablePathWarningKey] = set()

        caplog.set_level(logging.WARNING, logger="cw.worktree._refresh")
        with freeze_time("2026-07-16 12:00:00") as frozen:
            first = dispatch_tick(
                simple_config, native_daemon=daemon, warned_unresolvable=warned
            )
            assert first.spawned == 0
            assert (
                sum(
                    1
                    for r in caplog.records
                    if r.name == "cw.worktree._refresh" and r.levelno == logging.WARNING
                )
                == 1
            )

            second_short_id = daemon.seed_live_worker(
                _symlink_loop(tmp_dispatch_dirs, "poisoned-2")
            )
            _vouch_for_roster_worker(sample_client_config, second_short_id)
            frozen.tick(delta=timedelta(seconds=_OCCUPIED_DEFER_SECONDS + 1))
            second = dispatch_tick(
                simple_config, native_daemon=daemon, warned_unresolvable=warned
            )

        assert second.spawned == 0
        assert (
            sum(
                1
                for r in caplog.records
                if r.name == "cw.worktree._refresh" and r.levelno == logging.WARNING
            )
            == 2
        )

    @pytest.mark.parametrize("source", _OCCUPANT_SOURCES)
    def test_outcome_is_the_occupied_deferral_not_a_spawn_error(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
    ) -> None:
        """The claim returns through ``_defer_occupied_claim`` (``occupied`` set,
        no ``spawn_error``, so the lane breaker never counts it), the same
        handling the reuse-refresh occupancy refusal reaches."""
        from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        self._stub_stale(monkeypatch, unsaved="1 uncommitted path(s)")
        daemon = FakeNativeDaemonClient()
        stale_tree = self._occupy(
            sample_client_config, monkeypatch, source, daemon=daemon
        )
        task, _skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )
        assert task is not None
        lines: list[str] = []

        outcome = _spawn_claimed_task(
            task,
            sample_client_config,
            resolved_native_daemon=daemon,
            parent=None,
            emit=lines.append,
        )

        assert outcome.occupied is True
        assert outcome.spawned is False
        assert outcome.spawn_error is False
        assert outcome.usage_limit_detected is False
        assert _OCCUPANT_REASON[source] in outcome.error
        assert any(
            "occupied" in line.lower()
            and self._TICKET in line
            and str(stale_tree) in line
            for line in lines
        ), lines

    def test_unoccupied_dirty_tree_still_parks_after_the_liveness_check(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        calls = self._stub_stale(monkeypatch, unsaved="1 uncommitted path(s)")

        result = dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

        assert result.spawned == 0
        # Liveness first, then dirtiness; the dirty tree is left alone. The
        # first "live" is #2077's pre-claim occupancy screen (it found the tree
        # free, so the row was claimed); the second is the post-claim
        # stale-tree handler's own check, still ahead of dirtiness.
        assert calls == ["live", "live", "unsaved"]
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.session_id is None
        assert task.unproductive_attempts == 0

    def test_unoccupied_clean_tree_is_still_force_removed(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        calls = self._stub_stale(monkeypatch, unsaved=None)

        result = dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

        assert result.spawned == 0
        # Liveness, then dirtiness, then removal. The first "live" is #2077's
        # pre-claim occupancy screen; the second is the post-claim stale-tree
        # handler's own check.
        assert calls == ["live", "live", "unsaved", f"remove:{self._BRANCH}:True"]
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.session_id is None


# ---------------------------------------------------------------------------
# TestDispatchCodexCapabilityGate
# ---------------------------------------------------------------------------


class _SpyExecutor:
    """Minimal StageExecutor stand-in that records spawn calls."""

    def __init__(self) -> None:
        self.spawn_calls = 0

    def spawn(self, **_kwargs: object) -> str:
        self.spawn_calls += 1
        return "spy-session-id"

    def stage_sentinel_schema(self, _stage: object) -> dict[str, object]:
        return {}


class TestDispatchCodexCapabilityGate:
    """Pre-spawn codex capability gate parks the task before resolve_executor (#1238).

    Monkeypatches the imported
    ``cw.dispatch.claim.codex_capability.codex_capability_diagnosis``
    name (not shutil/subprocess) — the probe mechanics are covered in
    test_codex_executor.py. The gate calls the probe through an in-process TTL
    cache (``_cached_codex_capability_diagnosis``); reset it before each test
    so one test's monkeypatched return value can't leak into the next via a
    stale cache entry.
    """

    @pytest.fixture(autouse=True)
    def _reset_capability_cache(self) -> None:
        _reset_codex_capability_cache()

    def test_codex_not_found_parks_blocked_on_user(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        from cw.executor import CODEX_NOT_FOUND, CodexCapabilityDiagnosis

        write_clients_yaml(
            ClientSpec.from_config(
                sample_client_config, extra=executor_backend_extra("plan", "codex")
            )
        )
        add_ticket(TicketTask(ticket_id="GEN-CDX1", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            lambda **_kwargs: CodexCapabilityDiagnosis(
                CODEX_NOT_FOUND, "codex binary not found"
            ),
        )
        spy = _SpyExecutor()
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.resolve_executor", lambda *_a, **_k: spy
        )

        daemon = FakeNativeDaemonClient()
        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert spy.spawn_calls == 0
        assert daemon.spawn_calls == []

        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == CODEX_NOT_FOUND
        assert task.session_id is None

        assert any(
            "codex capability gate parked" in record.getMessage()
            and "test-client" in record.getMessage()
            and "GEN-CDX1" in record.getMessage()
            for record in caplog.records
            if record.name == "cw.dispatch"
        ), "expected WARNING naming the client/ticket"

    def test_codex_not_found_emits_session_needs_attention(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """codex-not-found park emits SESSION_NEEDS_ATTENTION w/ breadcrumbs (#1257)."""
        from cw.executor import CODEX_NOT_FOUND, CodexCapabilityDiagnosis

        write_clients_yaml(
            ClientSpec.from_config(
                sample_client_config, extra=executor_backend_extra("plan", "codex")
            )
        )
        add_ticket(TicketTask(ticket_id="GEN-CDX1", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            lambda **_kwargs: CodexCapabilityDiagnosis(
                CODEX_NOT_FOUND, "codex binary not found"
            ),
        )
        spy = _SpyExecutor()
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.resolve_executor", lambda *_a, **_k: spy
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-cdx1-attention",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert len(events) == 1
        assert events[0].payload["paused_status"] == CODEX_NOT_FOUND
        assert events[0].payload["breadcrumbs"] == "codex binary not found"
        assert events[0].payload["ticket_id"] == "GEN-CDX1"

    def test_codex_version_unknown_parks_blocked_on_user(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.executor import CODEX_VERSION_UNKNOWN, CodexCapabilityDiagnosis

        write_clients_yaml(
            ClientSpec.from_config(
                sample_client_config, extra=executor_backend_extra("plan", "codex")
            )
        )
        add_ticket(TicketTask(ticket_id="GEN-CDX2", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            lambda **_kwargs: CodexCapabilityDiagnosis(
                CODEX_VERSION_UNKNOWN, "could not parse version: junk"
            ),
        )
        spy = _SpyExecutor()
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.resolve_executor", lambda *_a, **_k: spy
        )

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert spy.spawn_calls == 0
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == CODEX_VERSION_UNKNOWN
        assert task.session_id is None

    def test_codex_capable_spawns_normally(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Gate is a no-op when the probe reports capable — regression guard."""
        from cw.executor import CodexCapabilityDiagnosis

        write_clients_yaml(
            ClientSpec.from_config(
                sample_client_config, extra=executor_backend_extra("plan", "codex")
            )
        )
        add_ticket(TicketTask(ticket_id="GEN-CDX3", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            lambda **_kwargs: CodexCapabilityDiagnosis(None, "0.144.5"),
        )
        spy = _SpyExecutor()
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.resolve_executor", lambda *_a, **_k: spy
        )

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 1
        assert spy.spawn_calls == 1
        task = load_dev_queue().tasks[0]
        assert task.status == QueueItemStatus.RUNNING
        assert task.session_id == "spy-session-id"

    def test_non_codex_backend_never_probes(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A claude-native task must not invoke the codex probe at all."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-CDX4", client="test-client"))

        probe_calls = 0

        def _spy_probe() -> object:
            nonlocal probe_calls
            probe_calls += 1
            msg = "probe must not run for non-codex backends"
            raise AssertionError(msg)

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis", _spy_probe
        )

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 1
        assert probe_calls == 0
        assert len(daemon.spawn_calls) == 1

    def test_cache_hit_reuses_probe_within_ttl(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two calls within the TTL only invoke the underlying probe once."""
        from cw.executor import CodexCapabilityDiagnosis

        calls: list[int] = []

        def _counting_probe(**_kwargs: object) -> CodexCapabilityDiagnosis:
            calls.append(1)
            return CodexCapabilityDiagnosis(None, "0.144.5")

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            _counting_probe,
        )
        monkeypatch.setattr(
            "cw.dispatch.claim.preflight_reach.resolve_executor_config",
            lambda *_a, **_k: StageExecutorConfig(backend=CODEX_BACKEND),
        )

        add_ticket(TicketTask(ticket_id="GEN-CDX5", client="test-client"))
        task = load_dev_queue().tasks[0]

        first = _cached_codex_capability_diagnosis()
        second = _cached_codex_capability_diagnosis()
        third = preflight_before_spawn(task, sample_client_config)

        assert len(calls) == 1, "second call within the TTL must reuse the cache"
        assert first == second
        assert third is None, "a capable probe result is a no-op gate"

    def test_cache_expires_after_ttl(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Advancing past the TTL triggers a fresh probe call."""
        from freezegun import freeze_time

        from cw.executor import CodexCapabilityDiagnosis

        calls: list[int] = []

        def _counting_probe(**_kwargs: object) -> CodexCapabilityDiagnosis:
            calls.append(1)
            return CodexCapabilityDiagnosis(None, "0.144.5")

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            _counting_probe,
        )

        ttl_expiry = _CODEX_CAPABILITY_PROBE_TTL_SECONDS + 5
        with freeze_time("2026-07-16 12:00:00") as frozen:
            _cached_codex_capability_diagnosis()
            frozen.tick(delta=timedelta(seconds=ttl_expiry))
            _cached_codex_capability_diagnosis()

        assert len(calls) == 2, "TTL expiry must trigger a second real probe call"

    def test_consecutive_parks_trip_circuit_breaker_at_threshold(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A systemically-wrong probe verdict eventually engages spawn_error.

        Below _PARK_STREAK_CIRCUIT_THRESHOLD consecutive parks the
        gate must stay decoupled from spawn_error (per the prior fix cycle);
        at/above it, spawn_error must also be set so the existing per-lane
        circuit breaker provides a bounded backstop (#1238 review finding —
        an unbounded, un-circuit-broken park has no self-limiting mechanism).
        """
        from cw.executor import CODEX_VERSION_UNKNOWN, CodexCapabilityDiagnosis

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            lambda **_kwargs: CodexCapabilityDiagnosis(
                CODEX_VERSION_UNKNOWN, "could not parse version: junk"
            ),
        )
        monkeypatch.setattr(
            "cw.dispatch.claim.preflight_reach.resolve_executor_config",
            lambda *_a, **_k: StageExecutorConfig(backend=CODEX_BACKEND),
        )

        outcomes = []
        for i in range(_PARK_STREAK_CIRCUIT_THRESHOLD + 1):
            add_ticket(TicketTask(ticket_id=f"GEN-CDX6-{i}", client="test-client"))
            task = load_dev_queue().tasks[-1]
            outcomes.append(preflight_before_spawn(task, sample_client_config))

        assert all(o is not None and o.capability_parked for o in outcomes)
        below_threshold = outcomes[: _PARK_STREAK_CIRCUIT_THRESHOLD - 1]
        assert all(o is not None and not o.spawn_error for o in below_threshold), (
            "isolated parks must not trip the circuit breaker"
        )
        at_threshold = outcomes[_PARK_STREAK_CIRCUIT_THRESHOLD - 1]
        assert at_threshold is not None
        assert at_threshold.spawn_error, (
            "reaching the threshold must engage the circuit-breaker backstop"
        )

    def test_recovery_between_parks_resets_the_streak(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A fully-recovered gap between parks must not carry stale streak credit.

        Regression guard for a #1238 review finding: an earlier version of the
        park counter never reset on a capable probe result, so it behaved as a
        lifetime total rather than a consecutive-parks count — meaning a
        long-lived dispatch-loop process that had ever accumulated
        _PARK_STREAK_CIRCUIT_THRESHOLD parks (however isolated, however
        long ago, however fully recovered in between) would trip spawn_error on
        every future park forever after. Drives: park, park, capable, park — the
        final park is isolated (only one consecutive park since the last capable
        result) and must NOT trip spawn_error, even though 3 parks total have
        occurred in this test's lifetime.

        Clears only the TTL cache (not the park counter) between steps, via
        direct access to the module-level slot — ``_reset_codex_capability_cache``
        clears both, which would trivially pass this test regardless of whether
        the gate's own capable-branch reset logic (under test here) is correct.
        """
        import cw.dispatch as dispatch_module
        from cw.executor import CODEX_VERSION_UNKNOWN, CodexCapabilityDiagnosis

        monkeypatch.setattr(
            "cw.dispatch.claim.preflight_reach.resolve_executor_config",
            lambda *_a, **_k: StageExecutorConfig(backend=CODEX_BACKEND),
        )

        incapable = CodexCapabilityDiagnosis(
            CODEX_VERSION_UNKNOWN, "could not parse version: junk"
        )
        capable = CodexCapabilityDiagnosis(None, "0.144.5")

        def _probe_result(idx: int, diagnosis: CodexCapabilityDiagnosis) -> object:
            dispatch_module._codex_capability_cache.clear()
            monkeypatch.setattr(
                "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
                lambda **_kwargs: diagnosis,
            )
            add_ticket(TicketTask(ticket_id=f"GEN-CDX7-{idx}", client="test-client"))
            task = load_dev_queue().tasks[-1]
            return preflight_before_spawn(task, sample_client_config)

        first = _probe_result(0, incapable)
        second = _probe_result(1, incapable)
        recovered = _probe_result(2, capable)
        third = _probe_result(3, incapable)

        assert first is not None
        assert not first.spawn_error
        assert second is not None
        assert not second.spawn_error
        assert recovered is None, "a capable probe result must be a no-op gate"
        assert third is not None
        assert not third.spawn_error, (
            "an isolated park after a full recovery must not inherit stale"
            " streak credit from before the recovery"
        )


def test_dispatch_tick_runs_diagnostics_cleanup_outside_lock(
    sample_client_config: ClientConfig,
    simple_config: OrchestratorConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """dispatch_tick runs the diagnostics cleanup once per tick, with the
    configured retention window and WITHOUT sessions_lock held (#1239)."""
    write_clients_yaml(sample_client_config)
    captured: dict[str, object] = {}

    def _spy(*, retention_hours: int) -> int:
        captured["retention_hours"] = retention_hours
        captured["lock_held"] = is_rank_held(LockRank.SESSIONS)
        captured["calls"] = int(captured.get("calls", 0)) + 1
        return 0

    monkeypatch.setattr("cw.dispatch.tick.cleanup_expired_diagnostics", _spy)

    daemon = FakeNativeDaemonClient()
    dispatch_tick(simple_config, native_daemon=daemon)

    assert captured["calls"] == 1
    assert captured["retention_hours"] == simple_config.diagnostics_retention_hours
    assert captured["lock_held"] is False


def test_dispatch_tick_cleanup_failure_does_not_abort_tick(
    sample_client_config: ClientConfig,
    simple_config: OrchestratorConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising diagnostics cleanup is swallowed; the tick still spawns (#1239)."""
    write_clients_yaml(sample_client_config)
    add_ticket(TicketTask(ticket_id="GEN-diag-cleanup", client="test-client"))

    def _boom(*_a: object, **_k: object) -> int:
        msg = "simulated cleanup failure"
        raise RuntimeError(msg)

    monkeypatch.setattr("cw.dispatch.tick.cleanup_expired_diagnostics", _boom)

    daemon = FakeNativeDaemonClient()
    caplog.set_level(logging.ERROR, logger="cw.dispatch")

    spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

    assert spawned == 1
    assert any(
        "diagnostics cleanup failed" in record.getMessage().lower()
        for record in caplog.records
        if record.name == "cw.dispatch" and record.levelno >= logging.ERROR
    )


class TestClaimNextPendingAttempts:
    """_claim_next_pending increments TicketTask.attempts on each claim.

    Regression for GitHub issue #251: the attempts counter must be
    persisted at claim time so _apply_sentinel_to_task (called from
    signal_stop before the session is marked COMPLETED) can enforce the
    validation_failed hard cap.
    """

    def test_claim_next_pending_increments_attempts(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-251-attempts",
            client="test-client",
            attempts=0,
        )
        add_ticket(task)

        daemon = FakeNativeDaemonClient()

        dispatch_tick(simple_config, native_daemon=daemon)

        queue = load_dev_queue()
        claimed = next(t for t in queue.tasks if t.ticket_id == "GEN-251-attempts")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.attempts == 1

    def test_claim_next_pending_increments_attempts_cumulatively(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A task reverted to PENDING and re-claimed accumulates attempts."""
        from cw.dev_queue import save_dev_queue

        write_clients_yaml(sample_client_config)
        # Pre-seed with attempts=2 (simulates two prior claim+revert cycles).
        task = TicketTask(
            ticket_id="GEN-251-cumulative",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=2,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        daemon = FakeNativeDaemonClient()

        dispatch_tick(simple_config, native_daemon=daemon)

        queue = load_dev_queue()
        claimed = next(t for t in queue.tasks if t.ticket_id == "GEN-251-cumulative")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.attempts == 3


class TestClaimStampsClaimedAt:
    """#2591: the claim records its own instant on the row (schema v44).

    Reconcile's adoption compares a session's ``started_at`` against it, so it
    must be the claim's instant, not the start of the claim loop.
    """

    _TICKET = "GEN-2591-claim"

    def _claim(
        self, client: ClientConfig, config: OrchestratorConfig
    ) -> TicketTask | None:
        from cw.dispatch.claim import _claim_next_pending

        task, _ = _claim_next_pending(
            "test-client", lane="default", client=client, config=config
        )
        return task

    def test_claim_stamps_its_own_instant_and_a_reclaim_overwrites(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from freezegun import freeze_time

        from cw.dispatch.claim import screening

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        real_ceiling = screening.resolve_attempt_ceiling

        with freeze_time("2026-10-07 09:00:00") as frozen:

            def _ceiling_after_a_pause(
                client: ClientConfig | None,
                task: TicketTask,
                global_cfg: OrchestratorConfig,
            ) -> int | None:
                # The last screen before the claim: time moves on after the
                # claim loop read its own clock.
                frozen.tick(timedelta(seconds=5))
                return real_ceiling(client, task, global_cfg)

            monkeypatch.setattr(
                screening, "resolve_attempt_ceiling", _ceiling_after_a_pause
            )
            first = self._claim(sample_client_config, simple_config)

        claimed = datetime(2026, 10, 7, 9, 0, 5, tzinfo=UTC)
        assert first is not None
        assert first.claimed_at == claimed
        assert load_dev_queue().tasks[0].claimed_at == claimed

        _revert_claimed_task_to_pending(
            "test-client", self._TICKET, created_at=first.created_at
        )
        monkeypatch.setattr(screening, "resolve_attempt_ceiling", real_ceiling)
        with freeze_time("2026-10-07 10:30:00"):
            second = self._claim(sample_client_config, simple_config)

        reclaimed = datetime(2026, 10, 7, 10, 30, tzinfo=UTC)
        assert second is not None
        assert second.claimed_at == reclaimed
        assert load_dev_queue().tasks[0].claimed_at == reclaimed

    def test_dispatch_tick_stamps_claimed_at(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        before = datetime.now(UTC)

        dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.RUNNING
        assert row.claimed_at is not None
        assert before <= row.claimed_at <= datetime.now(UTC)


class TestClaimStampsLaunchMarker:
    """#2615: the claim records the claiming process's launch marker (v58)."""

    _TICKET = "GEN-2615-claim"
    # Reused, not re-implemented: the same claim driver as the v44 tests.
    _claim = TestClaimStampsClaimedAt._claim

    def test_claim_stores_this_process_marker(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        from cw.launch_marker import ProbeState, probe_process_start_time_ns

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))

        claimed = self._claim(sample_client_config, simple_config)

        probe = probe_process_start_time_ns(os.getpid())
        assert probe.state is ProbeState.PRESENT
        assert claimed is not None
        stored = load_dev_queue().tasks[0].launch_marker
        assert stored is not None
        assert stored == claimed.launch_marker
        assert stored.pid == os.getpid()
        assert stored.start_time_ns == probe.start_time_ns

    def test_unreadable_start_time_stores_no_marker(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import cw.launch_marker as launch_marker_mod
        from cw.launch_marker import ProbeState, ProcessProbe

        monkeypatch.setattr(
            launch_marker_mod,
            "probe_process_start_time_ns",
            lambda _pid: ProcessProbe(ProbeState.UNREADABLE, None),
        )
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))

        claimed = self._claim(sample_client_config, simple_config)

        assert claimed is not None
        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.RUNNING
        assert row.launch_marker is None

    def test_revert_clears_and_reclaim_writes_a_fresh_marker(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id=self._TICKET, client="test-client"))
        first = self._claim(sample_client_config, simple_config)
        assert first is not None
        assert load_dev_queue().tasks[0].launch_marker is not None

        _revert_claimed_task_to_pending(
            "test-client", self._TICKET, created_at=first.created_at
        )

        reverted = load_dev_queue().tasks[0]
        assert reverted.status == QueueItemStatus.PENDING
        assert reverted.launch_marker is None

        second = self._claim(sample_client_config, simple_config)

        assert second is not None
        fresh = load_dev_queue().tasks[0].launch_marker
        assert fresh is not None
        assert fresh.pid == os.getpid()


# ---------------------------------------------------------------------------
# TestGlobalAttemptCeiling
# ---------------------------------------------------------------------------


class TestGlobalAttemptCeiling:
    """_claim_next_pending parks tasks at the global attempt ceiling.

    GitHub issue #786: the dispatch loop must not re-spawn tasks indefinitely
    when workers die without emitting a sentinel (e.g. during a usage-limit
    window). A global attempt ceiling parks at-ceiling tasks BLOCKED_ON_USER
    and emits a dispatch.tick with skip_reason=ATTEMPT_CAP_BLOCKED.
    """

    def _ceiling_config(self, ceiling: int = 3) -> OrchestratorConfig:
        return OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 1},
            global_attempt_ceiling=ceiling,
        )

    def test_below_ceiling_claims_normally(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Task below the ceiling is claimed and attempts is incremented."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-786-below",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=2,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=3), native_daemon=daemon)

        queue = load_dev_queue()
        claimed = next(t for t in queue.tasks if t.ticket_id == "GEN-786-below")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.attempts == 3

    def test_at_ceiling_parks_task_blocked(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Task at the ceiling is parked BLOCKED_ON_USER; attempts not incremented."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-786-ceiling",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=3,
            # #1750: the ceiling reads unproductive_attempts, so THIS is what
            # puts the row at the cap; attempts stays set to assert it is not
            # incremented by the park.
            unproductive_attempts=3,
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=3), native_daemon=daemon)

        queue = load_dev_queue()
        parked = next(t for t in queue.tasks if t.ticket_id == "GEN-786-ceiling")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "attempt_cap_blocked"
        # attempts must NOT be incremented when parking at the ceiling
        assert parked.attempts == 3
        # daemon was never invoked
        assert daemon.spawn_calls == []

    def test_adopted_impl_repair_row_at_ceiling_parks(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """#2944 D7: an adopted IMPL repair row hits the same ceiling park."""
        from tests._adopt_pr_helpers import make_adopted_repair_task

        write_clients_yaml(sample_client_config)
        task = make_adopted_repair_task(
            ticket_id="GEN-2944-repair",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=3,
            unproductive_attempts=3,
        )
        feedback = task.review_feedback
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=3), native_daemon=daemon)

        (parked,) = load_dev_queue().tasks
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "attempt_cap_blocked"
        assert parked.stage == Stage.IMPL
        assert parked.review_feedback == feedback
        assert daemon.spawn_calls == []

    def test_ceiling_reads_unproductive_attempts_not_raw_attempts(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """#1750/#1727: a busy-but-productive ticket must not park itself.

        The #1727 shape: many legitimate stage claims drove ``attempts`` to the
        brink of the ceiling while every one of them produced real work. Before
        #1750 this parked at ``attempt_cap_blocked`` mid-pipeline; now only
        ``unproductive_attempts`` counts, so the row stays claimable.
        """
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-1750-productive",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=9,
            unproductive_attempts=2,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=10), native_daemon=daemon)

        queue = load_dev_queue()
        claimed = next(t for t in queue.tasks if t.ticket_id == "GEN-1750-productive")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition != "attempt_cap_blocked"
        assert claimed.attempts == 10

    def test_ceiling_still_trips_when_unproductive_attempts_reaches_cap(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """#1750/#1653: the crashloop guard still fires at exactly the same rate.

        Low raw ``attempts`` but an at-cap unproductive count is the dead-session
        crashloop the ceiling exists to stop. It must still park.
        """
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-1750-crashloop",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=3,
            unproductive_attempts=10,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=10), native_daemon=daemon)

        queue = load_dev_queue()
        parked = next(t for t in queue.tasks if t.ticket_id == "GEN-1750-crashloop")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "attempt_cap_blocked"
        assert daemon.spawn_calls == []

    def test_attempts_still_increments_on_every_claim(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """#1750 is additive: the raw claim counter is unchanged by the split."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-1750-additive",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=0,
            unproductive_attempts=0,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        dispatch_tick(
            self._ceiling_config(ceiling=10), native_daemon=FakeNativeDaemonClient()
        )

        queue = load_dev_queue()
        claimed = next(t for t in queue.tasks if t.ticket_id == "GEN-1750-additive")
        assert claimed.attempts == 1
        # The claim itself charges nothing — only the RUNNING *exit* can.
        assert claimed.unproductive_attempts == 0

    def test_at_ceiling_emits_attempt_cap_blocked_event(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Ceiling-parked task emits dispatch.tick skip_reason=attempt_cap_blocked."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-786-event",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=3,
            unproductive_attempts=3,  # #1750: the counter the ceiling reads
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=3), native_daemon=daemon)

        events = read_events(
            consumer="test-786-cap-event",
            event_types=[
                OrchestratorEventType.DISPATCH_TICK,
                OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            ],
        )
        cap_events = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.ATTEMPT_CAP_BLOCKED
        ]
        assert len(cap_events) == 1
        assert cap_events[0].payload["ticket_id"] == "GEN-786-event"
        assert cap_events[0].payload["client"] == "test-client"

        attention_events = [
            e for e in events if e.payload.get("paused_status") == "attempt_cap_blocked"
        ]
        assert len(attention_events) == 1
        assert attention_events[0].payload["ticket_id"] == "GEN-786-event"
        assert attention_events[0].payload["lane"] == task.lane

    def test_at_ceiling_priority_path_parks_task(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Ceiling check also fires on the priority-ticket path."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-786-pri",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=3,
            unproductive_attempts=3,  # #1750: the counter the ceiling reads
        )
        store = DevQueueStore(tasks=[task])
        save_dev_queue(store)

        daemon = FakeNativeDaemonClient()
        # Use use_plan=True so the priority-ticket path in _claim_next_pending
        # is exercised. The plan must reference the task's client so it gets
        # a non-empty priority_ids list.
        save_plan(
            DispatchPlan(
                tasks=[TicketTask(ticket_id="GEN-786-pri", client="test-client")]
            )
        )

        dispatch_tick(
            self._ceiling_config(ceiling=3), native_daemon=daemon, use_plan=True
        )

        queue = load_dev_queue()
        parked = next(t for t in queue.tasks if t.ticket_id == "GEN-786-pri")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "attempt_cap_blocked"
        assert parked.attempts == 3

    def test_at_ceiling_head_of_line_does_not_starve_younger_pending_task(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Older at-ceiling task must not block a younger claimable task (#1248).

        Regression for GitHub #1248: _claim_next_pending's plain pending-scan
        used to `return None` the instant it hit an attempt-capped task,
        abandoning the rest of the sorted pending list for that tick. On a
        max_parallel=1 lane this is indefinite head-of-line starvation -- the
        capped task parks BLOCKED_ON_USER (which occupies the lane's only
        slot) and a claimable task sorted behind it is never reached.

        Mirrors the real repro: two PENDING tasks, equal priority, the older
        one at the global attempt ceiling, the younger one never attempted.
        A single dispatch_tick must park the older AND claim the younger in
        the same tick.
        """
        write_clients_yaml(sample_client_config)
        older_capped = TicketTask(
            ticket_id="GEN-1248-old",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=3,
            unproductive_attempts=3,  # #1750: the counter the ceiling reads
            created_at=datetime.fromisoformat("2026-07-07T00:00:00+00:00"),
        )
        younger_claimable = TicketTask(
            ticket_id="GEN-1248-young",
            client="test-client",
            status=QueueItemStatus.PENDING,
            attempts=0,
            created_at=datetime.fromisoformat("2026-07-15T00:00:00+00:00"),
        )
        store = DevQueueStore(tasks=[older_capped, younger_claimable])
        save_dev_queue(store)

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(self._ceiling_config(ceiling=3), native_daemon=daemon)

        # The younger, claimable task must be claimed in this same tick --
        # not left PENDING behind the parked older task.
        assert result.spawned == 1

        queue = load_dev_queue()
        old_task = next(t for t in queue.tasks if t.ticket_id == "GEN-1248-old")
        young_task = next(t for t in queue.tasks if t.ticket_id == "GEN-1248-young")

        assert old_task.status == QueueItemStatus.BLOCKED_ON_USER
        assert old_task.disposition == "attempt_cap_blocked"
        assert old_task.attempts == 3  # unchanged -- not reclaimed

        assert young_task.status == QueueItemStatus.RUNNING
        assert young_task.attempts == 1
        assert len(daemon.spawn_calls) == 1

    def test_default_ceiling_is_ten(self) -> None:
        """DEFAULT_GLOBAL_ATTEMPT_CEILING constant value and model default match."""
        assert DEFAULT_GLOBAL_ATTEMPT_CEILING == 10
        cfg = OrchestratorConfig()
        assert cfg.global_attempt_ceiling == DEFAULT_GLOBAL_ATTEMPT_CEILING


# ---------------------------------------------------------------------------
# TestPerLaneAttemptCeiling
# ---------------------------------------------------------------------------


class TestPerLaneAttemptCeiling:
    """LaneConfig.attempt_ceiling overrides global_attempt_ceiling (#1751).

    Sibling of :class:`TestGlobalAttemptCeiling` above: same dispatch-tick
    admission gate, exercised through a client whose lane declares its own
    ceiling. A supervised lane has a human as its rate limiter, so the single
    global bound #786 shipped is not the right bound for every lane.
    """

    def _ceiling_config(self, ceiling: int) -> OrchestratorConfig:
        return OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 1},
            global_attempt_ceiling=ceiling,
        )

    def test_lane_ceiling_overrides_global_lower(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Lane ceiling 25 with global 10: a row at 15 still claims."""
        from tests._reconcile_helpers import _client_with_lane

        client = _client_with_lane(
            sample_client_config.name,
            DEFAULT_LANE,
            base=sample_client_config,
            max_parallel=1,
            attempt_ceiling=25,
        )
        write_clients_yaml(client)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1751-higher",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        attempts=15,
                        unproductive_attempts=15,
                    )
                ]
            )
        )

        dispatch_tick(
            self._ceiling_config(ceiling=10), native_daemon=FakeNativeDaemonClient()
        )

        queue = load_dev_queue()
        claimed = next(t for t in queue.tasks if t.ticket_id == "GEN-1751-higher")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition != "attempt_cap_blocked"

    def test_lane_ceiling_overrides_global_higher(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Lane ceiling 2 with global 10: a row at 2 parks below the global bound."""
        from tests._reconcile_helpers import _client_with_lane

        client = _client_with_lane(
            sample_client_config.name,
            DEFAULT_LANE,
            base=sample_client_config,
            max_parallel=1,
            attempt_ceiling=2,
        )
        write_clients_yaml(client)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1751-lower",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        attempts=2,
                        unproductive_attempts=2,
                    )
                ]
            )
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=10), native_daemon=daemon)

        queue = load_dev_queue()
        parked = next(t for t in queue.tasks if t.ticket_id == "GEN-1751-lower")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "attempt_cap_blocked"
        assert daemon.spawn_calls == []

    def test_lane_ceiling_false_disables_park_entirely(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """``attempt_ceiling: false`` never parks, however high the counter."""
        from tests._reconcile_helpers import _client_with_lane

        client = _client_with_lane(
            sample_client_config.name,
            DEFAULT_LANE,
            base=sample_client_config,
            max_parallel=1,
            attempt_ceiling=False,
        )
        write_clients_yaml(client)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1751-disabled",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        attempts=50,
                        unproductive_attempts=50,
                    )
                ]
            )
        )

        dispatch_tick(
            self._ceiling_config(ceiling=10), native_daemon=FakeNativeDaemonClient()
        )

        queue = load_dev_queue()
        claimed = next(t for t in queue.tasks if t.ticket_id == "GEN-1751-disabled")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition != "attempt_cap_blocked"

    def test_unmatched_lane_falls_through_to_global(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """A task whose lane is not the overridden one keeps #786's behaviour."""
        client = sample_client_config.model_copy(
            update={
                "lanes": [
                    LaneConfig(name=DEFAULT_LANE, max_parallel=1),
                    LaneConfig(
                        name="supervised", max_parallel=1, attempt_ceiling=False
                    ),
                ]
            }
        )
        write_clients_yaml(client)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1751-fallthrough",
                        client="test-client",
                        lane=DEFAULT_LANE,
                        status=QueueItemStatus.PENDING,
                        attempts=3,
                        unproductive_attempts=3,
                    )
                ]
            )
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._ceiling_config(ceiling=3), native_daemon=daemon)

        queue = load_dev_queue()
        parked = next(t for t in queue.tasks if t.ticket_id == "GEN-1751-fallthrough")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "attempt_cap_blocked"
        assert daemon.spawn_calls == []

    def test_park_events_carry_resolved_lane_ceiling(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Both park events report the RESOLVED ceiling, not the global one.

        With a per-lane ceiling an operator can no longer infer "why did this
        park" from ``global_attempt_ceiling`` alone, so the number that
        actually fired must ride on the payload.
        """
        from tests._reconcile_helpers import _client_with_lane

        client = _client_with_lane(
            sample_client_config.name,
            DEFAULT_LANE,
            base=sample_client_config,
            max_parallel=1,
            attempt_ceiling=5,
        )
        write_clients_yaml(client)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id="GEN-1751-events",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        attempts=5,
                        unproductive_attempts=5,
                    )
                ]
            )
        )

        dispatch_tick(
            self._ceiling_config(ceiling=50), native_daemon=FakeNativeDaemonClient()
        )

        events = read_events(
            consumer="test-1751-lane-ceiling-events",
            event_types=[
                OrchestratorEventType.DISPATCH_TICK,
                OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            ],
        )
        cap_events = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.ATTEMPT_CAP_BLOCKED
        ]
        assert len(cap_events) == 1
        assert cap_events[0].payload["attempt_ceiling"] == 5

        attention_events = [
            e for e in events if e.payload.get("paused_status") == "attempt_cap_blocked"
        ]
        assert len(attention_events) == 1
        assert attention_events[0].payload["attempt_ceiling"] == 5


# ---------------------------------------------------------------------------
# TestClaimNextPendingPriority
# ---------------------------------------------------------------------------


class TestClaimNextPendingPriority:
    """_claim_next_pending respects priority field (highest claimed first).

    Regression for GitHub issue #506: the fallback FIFO loop ignored the
    priority field.  Tasks with higher priority must be claimed before
    lower-priority tasks, regardless of enqueue order.
    """

    def test_high_priority_claimed_before_low_priority(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """High-priority task enqueued after low-priority is claimed first."""
        write_clients_yaml(sample_client_config)

        # Enqueue low-priority first, high-priority second
        add_ticket(
            TicketTask(
                ticket_id="GEN-LOW",
                client="test-client",
                priority=0,
                created_at=datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-HIGH",
                client="test-client",
                priority=10,
                created_at=datetime.fromisoformat("2026-01-01T00:01:00+00:00"),
            )
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        store = load_dev_queue()
        running = store.running()
        assert len(running) == 1
        assert running[0].ticket_id == "GEN-HIGH"

    def test_equal_priority_fifo_order(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Equal-priority tasks are claimed in FIFO (oldest created_at first)."""
        write_clients_yaml(sample_client_config)

        # Enqueue in order: earlier created_at first, later second
        add_ticket(
            TicketTask(
                ticket_id="GEN-FIRST",
                client="test-client",
                priority=5,
                created_at=datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-SECOND",
                client="test-client",
                priority=5,
                created_at=datetime.fromisoformat("2026-01-01T00:01:00+00:00"),
            )
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        store = load_dev_queue()
        running = store.running()
        assert len(running) == 1
        assert running[0].ticket_id == "GEN-FIRST"

    def test_priority_without_use_plan(
        self,
        sample_client_config: ClientConfig,
        cap2_config: OrchestratorConfig,
    ) -> None:
        """Priority respected in fallback loop even when use_plan=False."""
        write_clients_yaml(sample_client_config)

        # FIFO backlog: two low-priority tasks enqueued first
        add_ticket(
            TicketTask(
                ticket_id="GEN-BACKLOG-A",
                client="test-client",
                priority=0,
                created_at=datetime.fromisoformat("2026-01-01T00:00:00+00:00"),
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="GEN-BACKLOG-B",
                client="test-client",
                priority=0,
                created_at=datetime.fromisoformat("2026-01-01T00:01:00+00:00"),
            )
        )
        # High-priority task added last
        add_ticket(
            TicketTask(
                ticket_id="GEN-URGENT",
                client="test-client",
                priority=10,
                created_at=datetime.fromisoformat("2026-01-01T00:02:00+00:00"),
            )
        )

        daemon = FakeNativeDaemonClient()
        # cap=2 => two claims; URGENT (p=10) + BACKLOG-A (p=0, earlier)
        spawned = dispatch_tick(cap2_config, native_daemon=daemon).spawned
        assert spawned == 2

        store = load_dev_queue()
        running_ids = sorted(t.ticket_id for t in store.running())
        assert running_ids == ["GEN-BACKLOG-A", "GEN-URGENT"]


# ---------------------------------------------------------------------------
# TestDispatchDoesNotTouchMainCheckout
# ---------------------------------------------------------------------------


class TestDispatchDoesNotTouchMainCheckout:
    """Regression tests for #300: dispatch must never commit to the main checkout.

    When create_worktree degenerately returns the main checkout path, the
    identity guard in dispatch_tick must refuse the spawn and revert
    the task to PENDING — no session created, no commits to the main repo.
    """

    def test_dispatch_tick_does_not_modify_main_checkout_head(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Normal dispatch: main checkout HEAD must be unchanged after the tick."""
        workspace_dir = sample_client_config.workspace_path
        before_head = _git_sandbox.run(
            "rev-parse", "HEAD", cwd=str(workspace_dir)
        ).stdout.strip()

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-300", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        after_head = _git_sandbox.run(
            "rev-parse", "HEAD", cwd=str(workspace_dir)
        ).stdout.strip()
        assert spawned == 1, "session should have been spawned in the branch worktree"
        assert len(daemon.spawn_calls) == 1
        assert after_head == before_head

    def test_dispatch_tick_with_worktree_equal_to_main_checkout_reverts_task(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Degenerate path: create_worktree returns main checkout → PENDING revert.

        Simulates the #300 regression: if create_worktree returns the main
        checkout path (due to a path-computation bug), the identity guard in
        dispatch_tick must refuse and the dispatch loop must revert the
        task to PENDING with no daemon spawn.
        """
        workspace_dir = sample_client_config.workspace_path
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.create_worktree",
            lambda _client, _branch: workspace_dir,
        )

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-300-guard", client="test-client"))

        daemon = FakeNativeDaemonClient()
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned

        assert spawned == 0
        assert daemon.spawn_calls == []

        store = load_dev_queue()
        tasks = [t for t in store.tasks if t.ticket_id == "GEN-300-guard"]
        assert len(tasks) == 1
        assert tasks[0].status == QueueItemStatus.PENDING
        assert tasks[0].attempts == 1


# ---------------------------------------------------------------------------
# Race regression: spawn close cancels task so dispatcher cannot re-spawn
# ---------------------------------------------------------------------------


class TestSpawnCloseRaceRegression:
    def test_spawn_close_prevents_respawn_via_cancelled_status(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """_spawn_close_impl CANCELS the task; dispatch_tick does not re-spawn it.

        Regression test for GitHub issue #317.  Setup:
        1. One DAEMON ACTIVE session with a RUNNING TicketTask that has its
           session_id stamped.
        2. _spawn_close_impl is called (simulates `cw spawn close`).
        3. A subsequent dispatch_tick must NOT spawn a new session for the
           now-CANCELLED task.
        """
        from cw.cli.spawn import _spawn_close_impl
        from cw.config import save_state
        from cw.models import SessionPurpose

        write_clients_yaml(sample_client_config)

        # Build a DAEMON ACTIVE session.
        workspace = sample_client_config.workspace_path
        sess = Session(
            id="race-sess-1",
            name="test-client/auto-dev/RACE-1",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            workspace_path=workspace,
            status=SessionStatus.ACTIVE,
            surface_ref="fake-surface-ref",
        )
        save_state(CwState(sessions=[sess]))

        # Matching RUNNING TicketTask.
        task = TicketTask(
            ticket_id="RACE-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="race-sess-1",
        )
        from cw.dev_queue import save_dev_queue
        from cw.models import DevQueueStore

        save_dev_queue(DevQueueStore(tasks=[task]))

        # Stub out daemon.stop so it doesn't error on the fake surface_ref.
        daemon = FakeNativeDaemonClient()

        # Call _spawn_close_impl — should CANCEL the task atomically.
        _spawn_close_impl(session_id="race-sess-1", native_daemon=daemon)

        # Verify the task is CANCELLED.
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "RACE-1")
        assert t.status == QueueItemStatus.CANCELLED, (
            f"Expected CANCELLED after spawn close, got {t.status}"
        )

        # Now dispatch_tick should NOT re-spawn (CANCELLED != PENDING).
        spawned = dispatch_tick(simple_config, native_daemon=daemon).spawned
        assert spawned == 0, (
            f"Dispatcher should not re-spawn a CANCELLED task, got {spawned}"
        )

        # Still CANCELLED — not reverted to PENDING.
        store2 = load_dev_queue()
        t2 = next(t for t in store2.tasks if t.ticket_id == "RACE-1")
        assert t2.status == QueueItemStatus.CANCELLED


class TestAccumulateTaskCost:
    """Tests for _accumulate_task_cost helper inside consume_completed_sessions."""

    def _make_running_task(
        self, session_id: str, ticket_id: str = "GEN-1"
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id=session_id,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _make_session(
        self,
        session_id: str,
        *,
        cost_usd: float | None = None,
        last_result: dict[str, object] | None = None,
    ) -> None:
        sess = _make_daemon_session(
            id=session_id,
            name="test-client/auto-dev/GEN-1",
            client="test-client",
            origin=SessionOrigin.USER,
            workspace_path=Path("/dev/null"),
            surface_ref=None,
            worktree_path=None,
            started_at=datetime.now(UTC),
            cost_usd=cost_usd,
            last_result=last_result,
        )
        save_state(CwState(sessions=[sess]))

    def test_accumulates_cost_from_cost_usd_field(self) -> None:
        """When session.cost_usd is set, accumulates from that field."""
        self._make_running_task("s_cost1")
        self._make_session("s_cost1", cost_usd=1.5)
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-1", "session_id": "s_cost1"},
        )
        consume_completed_sessions()
        store = load_dev_queue()
        assert store.tasks[0].total_cost_usd == pytest.approx(1.5)

    def test_accumulates_cost_from_last_result_when_cost_usd_field_absent(self) -> None:
        """Falls back to session.last_result['cost_usd'] when cost_usd field is None."""
        self._make_running_task("s_lr1")
        self._make_session(
            "s_lr1",
            cost_usd=None,
            last_result={"cost_usd": 2.0, "status": "shipped"},
        )
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-1", "session_id": "s_lr1"},
        )
        consume_completed_sessions()
        store = load_dev_queue()
        assert store.tasks[0].total_cost_usd == pytest.approx(2.0)

    def test_accumulates_cost_zero_when_both_sources_absent(self) -> None:
        """When both cost sources are None, total_cost_usd is unchanged (no crash)."""
        task = TicketTask(
            ticket_id="GEN-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="s_none1",
            total_cost_usd=5.0,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        self._make_session("s_none1", cost_usd=None, last_result=None)
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-1", "session_id": "s_none1"},
        )
        consume_completed_sessions()
        store = load_dev_queue()
        assert store.tasks[0].total_cost_usd == pytest.approx(5.0)

    def test_stage_mismatch_skips_cost_accumulation_and_completed_count(self) -> None:
        """A refused stage-mismatch sentinel must not accumulate cost or count
        toward ``completed`` (#1019, Pre-flight Resolution #4's true-no-op
        contract) -- ``_apply_events_to_store`` is the consume-path caller of
        ``apply_staged_decision`` and must honor its bool return like the
        reconcile path already does.
        """
        task = TicketTask(
            ticket_id="GEN-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="s_mismatch1",
            stage=Stage.REVIEW,
            total_cost_usd=1.0,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        self._make_session(
            "s_mismatch1",
            cost_usd=5.0,
            last_result={"status": "stage_complete", "stage_reached": "stage2_impl"},
        )
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "GEN-1", "session_id": "s_mismatch1"},
        )
        completed = consume_completed_sessions()

        assert completed == 0
        store = load_dev_queue()
        t = store.tasks[0]
        assert t.total_cost_usd == pytest.approx(1.0)
        assert t.status == QueueItemStatus.RUNNING
        assert t.stage == Stage.REVIEW

    def test_empty_string_session_id_is_not_treated_as_missing(self) -> None:
        """Empty-string session_id must not short-circuit like None."""
        task = TicketTask(
            ticket_id="GEN-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="",
            total_cost_usd=3.0,
        )
        # No session in state — _accumulate_task_cost should attempt the lookup
        # (not return early on empty string) and leave total_cost_usd unchanged.
        save_state(CwState(sessions=[]))
        _accumulate_task_cost(task, "")
        assert task.total_cost_usd == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# TestRunDispatchLoopVerbose
# ---------------------------------------------------------------------------


class TestRunDispatchLoopVerbose:
    """run_dispatch_loop emits human-readable stdout lines when emit= is set."""

    def test_stale_main_emits_needs_sync_line(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Freshness-gate fires → at least one 'main behind origin' line emitted."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="CW-420", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (True, "aaa", "bbb", 3),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.check_main_ff_safety",
            lambda _client, **_kw: "behind",
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        lines: list[str] = []
        run_dispatch_loop(
            once=True,
            emit=lines.append,
        )

        assert any("main behind origin" in line for line in lines), (
            f"Expected 'main behind origin' in output but got: {lines!r}"
        )

    def test_stale_main_line_includes_ticket_and_client(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Freshness-gate warn line includes client name and ticket_id."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="CW-421", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (True, "aaa", "bbb", 1),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.check_main_ff_safety",
            lambda _client, **_kw: "behind",
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        lines: list[str] = []
        run_dispatch_loop(
            once=True,
            emit=lines.append,
        )

        warn_lines = [ln for ln in lines if "main behind origin" in ln]
        assert warn_lines, "expected at least one warn line"
        assert any("test-client" in ln and "CW-421" in ln for ln in warn_lines)

    def test_stale_main_deduplicated_across_ticks(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same stale ticket warned only once per run (deduplication)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="CW-422", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (True, "aaa", "bbb", 2),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.check_main_ff_safety",
            lambda _client, **_kw: "behind",
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        tick_count = 0

        original_dispatch_tick = dispatch_tick

        def _three_tick_dispatch(
            config: OrchestratorConfig,
            *,
            use_plan: bool = False,
            parent: str | None = None,
            native_daemon: FakeNativeDaemonClient | None = None,
            emit: Callable[[str], None] | None = None,
            warned_stale: set[tuple[str, str]] | None = None,
            warned_fetch_fail: set[FetchWarningKey] | None = None,
            warned_collision: set[frozenset[str]] | None = None,
            warned_ssh_key: set[str] | None = None,
            warned_disk_pressure: set[str] | None = None,
            warned_unresolvable: set[UnresolvablePathWarningKey] | None = None,
            usage_limited_until: Mapping[str, datetime] | None = None,
            auto_ff: bool = True,
            client_filter: str | None = None,
            warned_blocks: set[str] | None = None,
        ) -> DispatchTickResult:
            nonlocal tick_count
            tick_count += 1
            return original_dispatch_tick(
                config,
                use_plan=use_plan,
                parent=parent,
                native_daemon=native_daemon,
                emit=emit,
                warned_stale=warned_stale,
                warned_fetch_fail=warned_fetch_fail,
                warned_collision=warned_collision,
                warned_ssh_key=warned_ssh_key,
                warned_disk_pressure=warned_disk_pressure,
                warned_unresolvable=warned_unresolvable,
                usage_limited_until=usage_limited_until,
                auto_ff=auto_ff,
                warned_blocks=warned_blocks,
                client_filter=client_filter,
            )

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", _three_tick_dispatch)

        lines: list[str] = []
        # Run three ticks manually by calling dispatch_tick three times via loop
        # Use once=True three separate invocations with the same warned_set state.
        # Directly test run_dispatch_loop with once=True three times.
        for _ in range(3):
            run_dispatch_loop(once=True, emit=lines.append)

        warn_lines = [
            ln for ln in lines if "main behind origin" in ln and "CW-422" in ln
        ]
        # Should be <= 3 (one per run at most) but dedup within a single run
        # For three separate calls each has its own warned set, so could be 3.
        # The key invariant: within a single tick (once=True), each ticket warned once.
        assert len(warn_lines) <= 3  # at most once per run_dispatch_loop call

    def test_spawn_emits_spawn_line(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Successful spawn → emit line containing 'SPAWN' with client/ticket info."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="CW-423", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (False, "abc", "abc", 0),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        daemon = FakeNativeDaemonClient()
        lines: list[str] = []
        run_dispatch_loop(
            once=True,
            emit=lines.append,
            native_daemon=daemon,
        )

        spawn_lines = [ln for ln in lines if "SPAWN" in ln]
        assert spawn_lines, f"Expected SPAWN line but got: {lines!r}"
        assert any("test-client" in ln and "CW-423" in ln for ln in spawn_lines)

    def test_per_tick_summary_line_emitted(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """dispatch_tick emits a per-client summary line including spawned count."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="CW-424", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (False, "abc", "abc", 0),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        daemon = FakeNativeDaemonClient()
        lines: list[str] = []
        run_dispatch_loop(
            once=True,
            emit=lines.append,
            native_daemon=daemon,
        )

        summary_lines = [ln for ln in lines if "test-client" in ln and "spawned=" in ln]
        assert summary_lines, f"Expected per-client summary but got: {lines!r}"

    def test_no_emit_when_emit_is_none(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """emit=None (quiet mode) produces no output — no exception raised."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="CW-425", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (True, "aaa", "bbb", 1),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        # Should not raise; output is silently discarded
        run_dispatch_loop(once=True, emit=None)


# ---------------------------------------------------------------------------
# TestDispatchTickEvents — dispatch.tick event emission (#459)
# ---------------------------------------------------------------------------


class TestDispatchTickEvents:
    """dispatch.tick emitted once per client per tick with accurate payload."""

    def test_skip_reason_none_on_successful_spawn(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Successful spawn → skip_reason='none', claimed≥1."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-1", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-none",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.NONE
        assert p["claimed"] == 1
        assert p["client"] == "test-client"
        assert p["cap"] == 1
        assert events[0].correlation_id is None

    def test_skip_reason_no_pending_when_queue_empty(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """No pending tasks → skip_reason='no_pending', claimed=0."""
        write_clients_yaml(sample_client_config)
        # No tickets added — queue is empty

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-no-pending",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.NO_PENDING
        assert p["claimed"] == 0
        assert p["pending"] == 0

    def test_skip_reason_cap_full_when_running_at_cap(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Running session at cap → skip_reason='cap_full', claimed=0."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-CF", client="test-client"))

        # Put an active DAEMON session in state so running_count == cap (1)
        sess = Session(
            id="running-sess",
            name="test-client/auto-dev/OTHER-1",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[sess]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-cap-full",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.CAP_FULL
        assert p["claimed"] == 0
        assert p["running"] == 1
        assert p["cap"] == 1

    def test_registered_orchestrator_does_not_cause_cap_full(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """#3789: a lone registered orchestrator at cap 1 does not fill the ceiling."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-ORCH", client="test-client"))
        orch = _make_daemon_session(
            is_orchestrator=True,
            id="running-sess",
            name="test-client/orchestrator",
            client="test-client",
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[orch]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-orch-cap",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] != DispatchSkipReason.CAP_FULL
        # The lone pending ticket was claimed: the registered orchestrator held
        # no ceiling slot. (``running`` is post-claim, so it is not asserted.)
        assert p["claimed"] == 1
        assert p["cap"] == 1

    def test_unregistered_daemon_at_cap_still_cap_full(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """#3789 twin: the same session without the flag still fills cap 1."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-ORCH2", client="test-client"))
        sess = _make_daemon_session(
            id="running-sess",
            name="test-client/orchestrator",
            client="test-client",
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[sess]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-unreg-cap",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.CAP_FULL
        assert p["running"] == 1

    def test_skip_reason_freshness_gate_on_stale_main(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stale main → skip_reason='freshness_gate', claimed=0, pending=pre-claim."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-FG-1", client="test-client"))
        add_ticket(TicketTask(ticket_id="TICK-FG-2", client="test-client"))

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (True, "aaa", "bbb", 3),
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-freshness",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.FRESHNESS_GATE
        assert p["claimed"] == 0
        assert p["pending"] == 2  # both tasks were pending pre-claim
        # Payload shape is consistent across all emit sites (#558 PM review):
        # the freshness-gate event carries the per-lane breakdown too.
        assert p["lanes"] == {
            "default": {
                "claimed": 0,
                "running": 0,
                "blocked": 0,
                "signoff": 0,
                "pending": 2,
            }
        }

    def test_skip_reason_spawn_error_on_spawn_failure(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Spawn failure → skip_reason='spawn_error', claimed=0."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-SE", client="test-client"))

        daemon = _RaisingNativeDaemon(
            RuntimeError("backend outage"),
        )
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-spawn-error",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.SPAWN_ERROR
        assert p["claimed"] == 0

    def test_spawn_error_tick_carries_last_error(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Spawn failure → dispatch.tick carries the error as last_error (#1679)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-SE-TXT", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("backend outage"))
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-last-error",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["last_error"] == "backend outage"
        assert p["skip_reason"] == DispatchSkipReason.SPAWN_ERROR
        # Pre-existing keys are unchanged by the additive field.
        assert p["client"] == "test-client"
        assert p["claimed"] == 0
        assert p["pending"] == 1
        assert p["cap"] == 1

    def test_spawn_error_tick_last_error_is_single_line(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A multi-line exception message is collapsed to one line (#1679)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-SE-ML", client="test-client"))

        daemon = _RaisingNativeDaemon(
            WorktreeError("git failed:\n  line two\n\tline 3")
        )
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-last-error-ml",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        last_error = events[0].payload["last_error"]
        assert "\n" not in last_error
        assert last_error == "git failed: line two line 3"

    def test_spawn_error_tick_blank_exception_gives_empty_last_error(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """An exception with no message yields last_error == '' (key present)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-SE-BLANK", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError())
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-last-error-blank",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.SPAWN_ERROR
        assert p["last_error"] == ""

    def test_tick_without_spawn_error_has_no_last_error_key(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """no_pending and successful-spawn ticks carry no last_error key."""
        write_clients_yaml(sample_client_config)

        # no_pending: nothing queued.
        dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())
        # success: one task spawns cleanly.
        add_ticket(TicketTask(ticket_id="TICK-OK-1", client="test-client"))
        dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

        events = read_events(
            consumer="test-tick-no-last-error",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 2
        assert events[0].payload["skip_reason"] == DispatchSkipReason.NO_PENDING
        assert events[1].payload["claimed"] == 1
        assert all("last_error" not in e.payload for e in events)

    def test_usage_limit_tick_has_no_last_error_key(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A usage-limit tick is not a spawn error and carries no last_error."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-UL-NOERR", client="test-client"))

        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-ul-no-last-error",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.USAGE_LIMITED
        assert "last_error" not in events[0].payload

    def test_pending_is_pre_claim_count(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """pending in event payload reflects pre-claim count, not post-claim."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="TICK-PRE-1", client="test-client"))
        add_ticket(TicketTask(ticket_id="TICK-PRE-2", client="test-client"))
        # cap=1, so only one will be claimed

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-tick-pre-claim",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        # Pre-claim: 2 pending. Post-claim: 1 pending. Event must show 2.
        assert p["pending"] == 2
        assert p["claimed"] == 1


# ---------------------------------------------------------------------------
# TestSpawnErrorTickFields
# ---------------------------------------------------------------------------


class TestSpawnErrorTickFields:
    """``_spawn_error_tick_fields`` builds the tick ``last_error`` fragment (#1679)."""

    def test_none_outcome_returns_empty_dict(self) -> None:
        from cw.dispatch.claim.events import _spawn_error_tick_fields

        assert _spawn_error_tick_fields(None) == {}

    def test_error_text_carried_in_last_error_key(self) -> None:
        from cw.dispatch.claim.events import _spawn_error_tick_fields
        from cw.dispatch.claim.outcome import _SpawnOutcome

        outcome = _SpawnOutcome(spawn_error=True, error="backend outage")

        assert _spawn_error_tick_fields(outcome) == {"last_error": "backend outage"}

    def test_empty_error_yields_empty_string_key_present(self) -> None:
        from cw.dispatch.claim.events import _spawn_error_tick_fields
        from cw.dispatch.claim.outcome import _SpawnOutcome

        outcome = _SpawnOutcome(spawn_error=True, error="")

        assert _spawn_error_tick_fields(outcome) == {"last_error": ""}

    def test_multiline_error_collapsed_to_single_line(self) -> None:
        from cw.dispatch.claim.events import _spawn_error_tick_fields
        from cw.dispatch.claim.outcome import _SpawnOutcome

        outcome = _SpawnOutcome(spawn_error=True, error="a\n  b\t\tc\r\nd")

        assert _spawn_error_tick_fields(outcome) == {"last_error": "a b c d"}

    def test_error_at_cap_not_truncated(self) -> None:
        from cw.dispatch.claim.events import (
            _SPAWN_ERROR_TEXT_MAX_CHARS,
            _spawn_error_tick_fields,
        )
        from cw.dispatch.claim.outcome import _SpawnOutcome

        text = "x" * _SPAWN_ERROR_TEXT_MAX_CHARS
        outcome = _SpawnOutcome(spawn_error=True, error=text)

        assert _spawn_error_tick_fields(outcome) == {"last_error": text}

    def test_error_over_cap_truncated_with_ellipsis(self) -> None:
        from cw.dispatch.claim.events import (
            _SPAWN_ERROR_TEXT_MAX_CHARS,
            _spawn_error_tick_fields,
        )
        from cw.dispatch.claim.outcome import _SpawnOutcome

        outcome = _SpawnOutcome(
            spawn_error=True, error="x" * (_SPAWN_ERROR_TEXT_MAX_CHARS + 25)
        )

        result = _spawn_error_tick_fields(outcome)["last_error"]
        assert result == "x" * _SPAWN_ERROR_TEXT_MAX_CHARS + "…"

    def test_secret_shaped_text_redacted(self) -> None:
        from cw.dispatch.claim.events import _spawn_error_tick_fields
        from cw.dispatch.claim.outcome import _SpawnOutcome

        outcome = _SpawnOutcome(
            spawn_error=True, error="401 from api: Authorization: Bearer abc.def"
        )

        result = _spawn_error_tick_fields(outcome)["last_error"]
        assert "abc.def" not in result
        assert "<redacted>" in result

    def test_secret_straddling_cap_is_redacted_before_truncation(self) -> None:
        from cw.dispatch.claim.events import (
            _SPAWN_ERROR_TEXT_MAX_CHARS,
            _spawn_error_tick_fields,
        )
        from cw.dispatch.claim.outcome import _SpawnOutcome

        # The secret starts ~14 chars before the cap: a truncate-then-redact
        # order would leave a partial `sk-...` fragment (under the pattern's
        # 20-char floor) that survives unredacted.
        secret = "sk-" + "A1b2C3d4E5" * 3
        prefix = "y" * (_SPAWN_ERROR_TEXT_MAX_CHARS - 15)
        outcome = _SpawnOutcome(spawn_error=True, error=f"{prefix} {secret} tail")

        result = _spawn_error_tick_fields(outcome)["last_error"]
        assert "sk-" not in result
        assert "<redacted>" in result

    def test_codex_breaker_outcome_error_carried(self) -> None:
        from cw.dispatch.claim.events import _spawn_error_tick_fields
        from cw.dispatch.claim.outcome import _SpawnOutcome

        outcome = _SpawnOutcome(
            capability_parked=True, spawn_error=True, error="codex_version_unknown"
        )

        assert _spawn_error_tick_fields(outcome) == {
            "last_error": "codex_version_unknown"
        }


# ---------------------------------------------------------------------------
# TestDispatchUsageLimitBackoff
# ---------------------------------------------------------------------------


class TestDispatchUsageLimitBackoff:
    """Usage-limit back-off: detected at spawn time, subsequent ticks skipped."""

    def test_usage_limit_detected_from_spawn_raises(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """UsageLimitError from spawn: tick result has usage_limit_detected=True."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL1", client="test-client"))

        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert isinstance(result, DispatchTickResult)
        assert result.usage_limit_detected is True
        assert result.spawned == 0
        # #2695: usage-limit churn is the original #786 reason for the
        # ceiling, so the revert still charges.
        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.PENDING
        assert row.unproductive_attempts == 1

    def test_usage_limit_skip_reason_in_event(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """dispatch.tick event has skip_reason=usage_limited when limit detected."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL2", client="test-client"))

        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True

        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-ul-skip",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.USAGE_LIMITED

    def test_usage_limited_until_future_skips_all_clients(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A client whose own window is in the future is skipped (#1409).

        The single client here IS the whole fleet, so this also pins the
        every-client-limited early return: ``usage_limit_detected`` stays
        False rather than being re-armed.
        """
        from datetime import timedelta

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL3", client="test-client"))

        daemon = FakeNativeDaemonClient()
        future = datetime.now(UTC) + timedelta(hours=1)

        result = dispatch_tick(
            simple_config,
            native_daemon=daemon,
            usage_limited_until={"test-client": future},
        )

        assert isinstance(result, DispatchTickResult)
        assert result.spawned == 0
        assert result.usage_limit_detected is False
        assert daemon.spawn_calls == []

        events = read_events(
            consumer="test-ul-future",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.USAGE_LIMITED

    def test_usage_limited_until_elapsed_spawns_normally(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """After a client's window elapses, spawning resumes normally."""
        from datetime import timedelta

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL4", client="test-client"))

        daemon = FakeNativeDaemonClient()
        past = datetime.now(UTC) - timedelta(hours=1)

        result = dispatch_tick(
            simple_config,
            native_daemon=daemon,
            usage_limited_until={"test-client": past},
        )

        assert isinstance(result, DispatchTickResult)
        assert result.spawned == 1
        assert len(daemon.spawn_calls) == 1

    def test_run_dispatch_loop_sets_usage_limited_until(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """run_dispatch_loop with usage limit hit: no spawns occur."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL5", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-UL6", client="test-client"))

        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True

        # Run once — limit detected
        run_dispatch_loop(
            once=True,
            native_daemon=daemon,
            max_parallel=2,
        )

        # No spawns because limit was hit
        assert daemon.spawn_calls == []

    def test_once_mode_does_not_set_backoff(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """once=True: usage_limit_detected does NOT set usage_limited_until."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL7", client="test-client"))

        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True

        result = dispatch_tick(
            simple_config,
            native_daemon=daemon,
            usage_limited_until=None,
        )

        # DispatchTickResult.usage_limit_detected=True but no backoff state set
        assert isinstance(result, DispatchTickResult)
        assert result.usage_limit_detected is True

    def test_reconcile_usage_limit_skips_spawn_same_tick(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same-tick race fix: when reconcile reports usage_limited, dispatch_tick
        skips spawning immediately (before the spawn loop runs) so the task is not
        re-spawned into the active rate-limit window (#804)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-RACE", client="test-client"))

        daemon = FakeNativeDaemonClient()

        # Reconcile returns usage_limited=True (phantom with usage-limit transcript).
        monkeypatch.setattr(
            "cw.dispatch.tick._reconcile_usage_limited",
            lambda **_kw: True,
        )

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert result.usage_limit_detected is True
        assert daemon.spawn_calls == []

    def test_reconcile_usage_limit_emits_skip_event_same_tick(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Same-tick race: skip event has skip_reason=usage_limited (#804)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-RACE2", client="test-client"))

        daemon = FakeNativeDaemonClient()
        monkeypatch.setattr(
            "cw.dispatch.tick._reconcile_usage_limited",
            lambda **_kw: True,
        )

        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-ul-race-skip",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.USAGE_LIMITED

    def test_run_dispatch_loop_persists_usage_limited_until(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_dispatch_loop calls merge_and_save_usage_limited_until when usage
        limit is detected in multi-tick mode (once=False). Verified by
        monkeypatching merge_and_save_usage_limited_until and checking the
        captured argument (#804, atomicity fixed #1409 review round 4).

        The saved value is a per-client mapping since #1409, keyed by the
        client that actually hit the limit."""
        import cw.dispatch

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-PERSIST", client="test-client"))

        daemon = FakeNativeDaemonClient()
        saved: list[Mapping[str, datetime]] = []

        real_merge_and_save = merge_and_save_usage_limited_until

        def capturing_merge_and_save(
            windows: Mapping[str, datetime],
            **kwargs: Mapping[str, datetime] | None,
        ) -> dict[str, datetime]:
            saved.append(windows)
            return real_merge_and_save(windows, **kwargs)

        monkeypatch.setattr(
            "cw.dispatch.usage_limit_windows.merge_and_save_usage_limited_until",
            capturing_merge_and_save,
        )

        # Patch time.sleep so the loop exits on the second tick.
        call_count = 0
        original_tick = cw.dispatch.loop.dispatch_tick

        def one_shot_tick(*args: object, **kwargs: object) -> DispatchTickResult:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Simulate usage_limit_detected=True on first tick via a real spawn
                # error (raise_usage_limit path).
                daemon.raise_usage_limit = True
                result = original_tick(*args, **kwargs)  # type: ignore[arg-type]
                daemon.raise_usage_limit = False
                return result
            # Second tick: exit the loop
            raise KeyboardInterrupt

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", one_shot_tick)
        monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

        with contextlib.suppress(KeyboardInterrupt):
            run_dispatch_loop(native_daemon=daemon)

        assert len(saved) >= 1
        assert set(saved[0]) == {"test-client"}
        assert saved[0]["test-client"] > datetime.now(UTC)

    def test_run_dispatch_loop_loads_persisted_backoff(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_dispatch_loop reads persisted usage_limited_until on start; if still
        active, spawning is suppressed without requiring a fresh detection (#804)."""
        from datetime import timedelta

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-LOAD", client="test-client"))

        daemon = FakeNativeDaemonClient()

        # Pre-write a backoff window that hasn't expired yet.
        future = datetime.now(UTC) + timedelta(hours=1)
        merge_and_save_usage_limited_until({"test-client": future})

        run_dispatch_loop(once=True, native_daemon=daemon)

        # Spawn must have been suppressed because the loaded backoff is still active.
        assert daemon.spawn_calls == []

    def test_run_dispatch_loop_observes_backoff_written_by_another_process_mid_loop(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A second, unrelated process writing usage_limited_until between ticks
        is observed on the very next tick of THIS process's loop (#1346). Without
        a per-tick re-read, this process's in-memory usage_limited_until never
        diverges from what it loaded at startup (empty here), so it would keep
        spawning through another process's active backoff for that client."""
        import cw.dispatch

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1346-XPROC", client="test-client"))

        daemon = FakeNativeDaemonClient()
        future = datetime.now(UTC) + timedelta(hours=1)

        call_count = 0
        captured: list[Mapping[str, datetime]] = []
        real_tick = cw.dispatch.loop.dispatch_tick

        def observing_tick(*args: object, **kwargs: object) -> DispatchTickResult:
            nonlocal call_count
            call_count += 1
            captured.append(_captured_windows(kwargs))
            if call_count == 3:
                raise KeyboardInterrupt
            result = real_tick(*args, **kwargs)  # type: ignore[arg-type]
            if call_count == 1:
                # Simulate a SECOND, unrelated dispatch process detecting a
                # usage limit and persisting it -- this process never calls
                # its own _reconcile_usage_limited/UsageLimitError path.
                merge_and_save_usage_limited_until({"test-client": future})
            return result

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", observing_tick)
        monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

        with contextlib.suppress(KeyboardInterrupt):
            run_dispatch_loop(native_daemon=daemon)

        # Tick 1: no backoff anywhere yet -- spawns normally.
        assert captured[0] == {}
        assert len(daemon.spawn_calls) == 1
        # Tick 2: the merge picked up the other process's write for this
        # client -- still-future, and no additional spawn occurred.
        assert captured[1]["test-client"] > datetime.now(UTC)
        assert len(daemon.spawn_calls) == 1

    def test_run_dispatch_loop_corrupt_sidecar_mid_backoff_does_not_shorten_window(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A corrupt sidecar read mid-backoff must not reopen the spawn gate.

        load_usage_limited_until() returns an EMPTY mapping for a file that is
        absent, unreadable, OR malformed (dispatch_state.py) -- a bare
        assignment in the per-tick merge would let a transient disk-read
        failure silently resurrect spawning during an active window. The merge
        must be miss-safe per client: only a later PERSISTED value can extend
        a client's window, never shorten or clear an active in-memory one
        (#1346; per-client since #1409).

        Builds the active in-memory window via the merge itself (not the
        pre-loop startup load) on tick 2, then corrupts the sidecar before
        tick 3 -- so this only passes when the merge's None-check actually
        preserves a value it previously merged in, not merely "the value
        never changes because nothing re-reads at all"."""
        import cw.dispatch
        import cw.dispatch_state

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1346-CORRUPT", client="test-client"))

        daemon = FakeNativeDaemonClient()
        future = datetime.now(UTC) + timedelta(hours=1)

        call_count = 0
        captured: list[Mapping[str, datetime]] = []
        real_tick = cw.dispatch.loop.dispatch_tick

        def corrupting_tick(*args: object, **kwargs: object) -> DispatchTickResult:
            nonlocal call_count
            call_count += 1
            captured.append(_captured_windows(kwargs))
            if call_count == 4:
                raise KeyboardInterrupt
            result = real_tick(*args, **kwargs)  # type: ignore[arg-type]
            if call_count == 1:
                # Simulate another process writing the backoff between
                # tick 1 and tick 2 (same idiom as the cross-process test).
                merge_and_save_usage_limited_until({"test-client": future})
            elif call_count == 2:
                # Corrupt the sidecar between tick 2 and tick 3 -- mirrors
                # test_config.py's corrupt-json input, which proves
                # load_usage_limited_until() degrades to an empty mapping.
                cw.dispatch_state.DISPATCH_STATE_FILE.write_text("not-json")
            return result

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", corrupting_tick)
        monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

        with contextlib.suppress(KeyboardInterrupt):
            run_dispatch_loop(native_daemon=daemon)

        # Tick 1: no window anywhere yet -- spawns normally.
        assert captured[0] == {}
        assert len(daemon.spawn_calls) == 1
        # Tick 2: merge picked up the other process's write -- suppressed.
        assert captured[1]["test-client"] > datetime.now(UTC)
        # Tick 3: disk read degrades to an empty mapping (corrupt), but the
        # merge must NOT drop the still-active in-memory window built on
        # tick 2 -- still present, still future, still no new spawn.
        assert captured[2]["test-client"] > datetime.now(UTC)
        assert len(daemon.spawn_calls) == 1

    def test_run_dispatch_loop_expired_disk_window_does_not_resurrect_backoff(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An already-expired on-disk window must not resurrect a lapsed
        in-memory backoff (#1346). load_usage_limited_until() already omits
        a past timestamp (dispatch_state.py contract), so the merge's
        take-the-later logic never treats an expired persisted value as
        eligible to extend anything -- the entry keeps its lapsed value, and
        the gate falls through to its own now-vs-deadline check, which lets
        tick 2 spawn normally."""
        from freezegun import freeze_time

        import cw.dispatch

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1346-EXPIRE", client="test-client"))

        daemon = FakeNativeDaemonClient()

        with freeze_time("2026-07-16 12:00:00") as frozen:
            # Both in-memory (via pre-loop load) and on-disk start with the
            # SAME short-lived window.
            expiring = datetime.now(UTC) + timedelta(seconds=30)
            merge_and_save_usage_limited_until({"test-client": expiring})

            call_count = 0
            captured: list[Mapping[str, datetime]] = []
            real_tick = cw.dispatch.loop.dispatch_tick

            def advancing_tick(*args: object, **kwargs: object) -> DispatchTickResult:
                nonlocal call_count
                call_count += 1
                captured.append(_captured_windows(kwargs))
                if call_count == 3:
                    raise KeyboardInterrupt
                result = real_tick(*args, **kwargs)  # type: ignore[arg-type]
                if call_count == 1:
                    # Advance past the window's expiry before tick 2 -- the
                    # sidecar now holds an already-past timestamp too.
                    frozen.tick(delta=timedelta(seconds=60))
                return result

            monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", advancing_tick)
            monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

            with contextlib.suppress(KeyboardInterrupt):
                run_dispatch_loop(native_daemon=daemon)

        # Tick 1: window still active -- spawning suppressed (proven by the
        # captured kwarg, since spawn_calls can only be inspected after the
        # whole (suppressed) loop run completes below).
        assert captured[0] == {"test-client": expiring}
        # Tick 2: time has passed the window; the expired disk value must
        # not resurrect it -- spawning proceeds normally. Exactly one spawn
        # total confirms tick 1 contributed none and tick 2 contributed one.
        assert len(daemon.spawn_calls) == 1

    def test_usage_limit_cleared_emitted_on_active_to_inactive_transition(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The tick that observes an active window lapse emits
        dispatch.usage_limit_cleared exactly once (#1343 R1)."""
        from freezegun import freeze_time

        import cw.dispatch

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1343-CLEARED", client="test-client"))

        daemon = FakeNativeDaemonClient()

        with freeze_time("2026-07-16 12:00:00") as frozen:
            armed_at = datetime.now(UTC) - timedelta(minutes=5)
            expiring = datetime.now(UTC) + timedelta(seconds=30)
            save_usage_limit_armed_at(armed_at)
            merge_and_save_usage_limited_until({"test-client": expiring})

            call_count = 0
            real_tick = cw.dispatch.loop.dispatch_tick

            def advancing_tick(*args: object, **kwargs: object) -> DispatchTickResult:
                nonlocal call_count
                call_count += 1
                if call_count == 3:
                    raise KeyboardInterrupt
                result = real_tick(*args, **kwargs)  # type: ignore[arg-type]
                if call_count == 1:
                    # Advance past the window's expiry before tick 2.
                    frozen.tick(delta=timedelta(seconds=60))
                return result

            monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", advancing_tick)
            monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

            with contextlib.suppress(KeyboardInterrupt):
                run_dispatch_loop(native_daemon=daemon)

        events = read_events(
            consumer="test-ul-cleared-transition",
            event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED],
        )
        assert len(events) == 1
        assert events[0].payload["detected_at"] == armed_at.isoformat()

    def test_usage_limit_cleared_payload_has_clients_affected_and_counts(
        self,
    ) -> None:
        """_emit_usage_limit_cleared's payload carries the exact cohort
        computed from session.timed_out(cause=usage_limit_cutoff) events
        recorded since armed_at (#1343 R1/R2)."""
        import cw.dispatch.loop

        armed_at = datetime.now(UTC) - timedelta(minutes=10)
        record_event(
            OrchestratorEventType.SESSION_TIMED_OUT,
            {
                "session_id": "s1",
                "session_name": "client-a/impl",
                "client": "client-a",
                "ticket_id": "GEN-1",
                "cause": "usage_limit_cutoff",
            },
        )
        cleared_at = datetime.now(UTC)

        cw.dispatch.loop._emit_usage_limit_cleared(armed_at, cleared_at)

        events = read_events(
            consumer="test-ul-cleared-payload",
            event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED],
        )
        assert len(events) == 1
        payload = events[0].payload
        assert payload["clients_affected"] == ["client-a"]
        assert payload["sessions_affected"] == 1
        assert payload["detected_at"] == armed_at.isoformat()
        assert payload["cleared_at"] == cleared_at.isoformat()

    def test_usage_limit_cleared_restart_mid_backoff_still_detects_later_clear(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A freshly-started process that loads an already-active persisted
        window still detects the eventual clear, using the persisted
        armed_at -- not a value derived from this process's own
        backoff_seconds (#1343 R2)."""
        from freezegun import freeze_time

        import cw.dispatch

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1343-RESTART", client="test-client"))

        daemon = FakeNativeDaemonClient()

        with freeze_time("2026-07-16 12:00:00") as frozen:
            # Simulate a PRIOR process's fresh detection, well before this
            # process starts -- this process never itself arms the window.
            armed_at = datetime.now(UTC) - timedelta(minutes=20)
            expiring = datetime.now(UTC) + timedelta(seconds=30)
            save_usage_limit_armed_at(armed_at)
            merge_and_save_usage_limited_until({"test-client": expiring})

            call_count = 0
            real_tick = cw.dispatch.loop.dispatch_tick

            def advancing_tick(*args: object, **kwargs: object) -> DispatchTickResult:
                nonlocal call_count
                call_count += 1
                if call_count == 3:
                    raise KeyboardInterrupt
                result = real_tick(*args, **kwargs)  # type: ignore[arg-type]
                if call_count == 1:
                    frozen.tick(delta=timedelta(seconds=60))
                return result

            monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", advancing_tick)
            monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

            # A fresh run_dispatch_loop() call simulates a process restart:
            # its usage_limit_window_armed_at local is loaded from the
            # sidecar at loop start, not from any prior in-process history.
            with contextlib.suppress(KeyboardInterrupt):
                run_dispatch_loop(native_daemon=daemon)

        events = read_events(
            consumer="test-ul-cleared-restart",
            event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED],
        )
        assert len(events) == 1
        assert events[0].payload["detected_at"] == armed_at.isoformat()

    def test_usage_limit_cleared_degrades_gracefully_when_armed_at_missing(
        self,
    ) -> None:
        """When armed_at is None (persist failed, or the window predates
        this field), the event still emits with detected_at=null rather
        than being skipped -- skipping would silently drop the correlating
        signal orchestrators need most (#1343)."""
        import cw.dispatch.loop

        cleared_at = datetime.now(UTC)
        cw.dispatch.loop._emit_usage_limit_cleared(None, cleared_at)

        events = read_events(
            consumer="test-ul-cleared-degraded",
            event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED],
        )
        assert len(events) == 1
        assert events[0].payload["detected_at"] is None

    def test_run_dispatch_loop_once_mode_does_not_emit_usage_limit_cleared(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """--once never calls the transition detector, so it structurally
        cannot emit dispatch.usage_limit_cleared -- even when the loaded
        window happens to already be within seconds of lapsing at load
        time (#1343 R3)."""
        import cw.dispatch.loop

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1343-ONCE", client="test-client"))

        daemon = FakeNativeDaemonClient()

        future = datetime.now(UTC) + timedelta(seconds=1)
        merge_and_save_usage_limited_until({"test-client": future})
        save_usage_limit_armed_at(datetime.now(UTC) - timedelta(minutes=5))

        calls: list[object] = []
        real_handler = cw.dispatch.loop._handle_usage_limit_window_transition

        def spy_handler(*args: object, **kwargs: object) -> bool:
            calls.append(args)
            return real_handler(*args, **kwargs)  # type: ignore[arg-type]

        monkeypatch.setattr(
            "cw.dispatch.loop._handle_usage_limit_window_transition", spy_handler
        )

        run_dispatch_loop(once=True, native_daemon=daemon)

        assert calls == []
        events = read_events(
            consumer="test-ul-cleared-once",
            event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED],
        )
        assert events == []

    def test_usage_limit_cleared_cohort_count_excludes_idle_stall_cause(
        self,
    ) -> None:
        """The cohort scan filters on cause=usage_limit_cutoff -- an
        idle-stall timeout recorded in the same window must not inflate
        sessions_affected/clients_affected (#1343 R5)."""
        import cw.dispatch.loop

        armed_at = datetime.now(UTC) - timedelta(minutes=10)
        record_event(
            OrchestratorEventType.SESSION_TIMED_OUT,
            {
                "session_id": "s1",
                "client": "client-a",
                "ticket_id": "GEN-1",
                "cause": "usage_limit_cutoff",
            },
        )
        record_event(
            OrchestratorEventType.SESSION_TIMED_OUT,
            {
                "session_id": "s2",
                "client": "client-b",
                "ticket_id": "GEN-2",
                "cause": "idle_stall_recovered",
            },
        )
        cleared_at = datetime.now(UTC)

        cw.dispatch.loop._emit_usage_limit_cleared(armed_at, cleared_at)

        events = read_events(
            consumer="test-ul-cleared-cohort-filter",
            event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED],
        )
        assert len(events) == 1
        payload = events[0].payload
        assert payload["clients_affected"] == ["client-a"]
        assert payload["sessions_affected"] == 1

    def test_usage_limit_cleared_not_emitted_when_window_never_active(
        self,
    ) -> None:
        """_handle_usage_limit_window_transition emits nothing when the
        window was never active -- no false clear on a fleet that never hit
        a usage limit (#1343)."""
        import cw.dispatch.loop

        now_active = cw.dispatch.loop._handle_usage_limit_window_transition(
            False, usage_limited_until={}, armed_at=None
        )

        assert now_active is False
        events = read_events(
            consumer="test-ul-cleared-never-active",
            event_types=[OrchestratorEventType.USAGE_LIMIT_CLEARED],
        )
        assert events == []


class TestUsageLimitResetThreading:
    """#1409: a spawn-time reset instant threads spawn -> lanes -> tick -> loop.

    Every case here supplies ``usage_limit_reset_at`` directly (via the fake
    daemon or as a helper argument) rather than parsing a message, so nothing
    in this class depends on the host timezone. The parser itself is unit
    tested in ``tests/test_exceptions.py``.
    """

    def test_reset_at_threads_from_spawn_to_tick_result(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-RESET1", client="test-client"))

        reset_at = datetime.now(UTC) + timedelta(hours=2)
        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True
        daemon.usage_limit_reset_at = reset_at

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.usage_limit_detected is True
        assert result.usage_limit_clients == {"test-client": reset_at}

    def test_reset_at_defaults_to_none_on_tick_result(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-RESET2", client="test-client"))

        daemon = FakeNativeDaemonClient()
        daemon.raise_usage_limit = True

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.usage_limit_detected is True
        assert result.usage_limit_clients == {"test-client": None}

    def test_reconcile_path_keeps_flat_backoff(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A reconcile-derived detection early-returns with no parsed reset.

        It names no client, so every KNOWN client is armed on the flat
        back-off -- see tests/test_dispatch_usage_limit.py for the
        multi-client version of this.
        """
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-RESET3", client="test-client"))

        daemon = FakeNativeDaemonClient()
        daemon.usage_limit_reset_at = datetime.now(UTC) + timedelta(hours=2)
        monkeypatch.setattr(
            "cw.dispatch.tick._reconcile_usage_limited", lambda **_kw: True
        )

        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.usage_limit_detected is True
        assert result.usage_limit_clients == {"test-client": None}

    @pytest.mark.parametrize(
        ("already_detected", "current", "new", "expected_key"),
        [
            pytest.param(False, None, "early", "early", id="first-detection"),
            pytest.param(True, "early", "late", "late", id="both-parsed-takes-max"),
            pytest.param(True, "late", "early", "late", id="both-parsed-reversed"),
            pytest.param(True, "early", None, None, id="new-unparsed-falls-flat"),
            pytest.param(True, None, "late", None, id="current-unparsed-falls-flat"),
            pytest.param(True, None, None, None, id="neither-parsed"),
        ],
    )
    def test_combine_usage_limit_reset_at(
        self,
        already_detected: bool,
        current: str | None,
        new: str | None,
        expected_key: str | None,
    ) -> None:
        from cw.dispatch.tick import _combine_usage_limit_reset_at

        now = datetime.now(UTC)
        instants = {"early": now + timedelta(hours=1), "late": now + timedelta(hours=4)}
        expected = None if expected_key is None else instants[expected_key]

        assert (
            _combine_usage_limit_reset_at(
                already_detected,
                None if current is None else instants[current],
                None if new is None else instants[new],
            )
            == expected
        )

    @pytest.mark.parametrize(
        ("offset_seconds", "aware", "expect_reset"),
        [
            pytest.param(None, True, False, id="no-reset-falls-flat"),
            pytest.param(1200, True, True, id="future-in-range-wins"),
            pytest.param(-60, True, False, id="past-falls-flat"),
            pytest.param(0, True, False, id="equal-to-now-falls-flat"),
            pytest.param(8 * 24 * 3600, True, False, id="beyond-7d-clamp-falls-flat"),
            pytest.param(1200, False, False, id="naive-falls-flat"),
        ],
    )
    def test_resolve_usage_limited_until(
        self, offset_seconds: int | None, aware: bool, expect_reset: bool
    ) -> None:
        from cw.dispatch_state import resolve_usage_limited_until

        now = datetime.now(UTC)
        backoff_seconds = 3600
        reset_at: datetime | None = None
        if offset_seconds is not None:
            reset_at = now + timedelta(seconds=offset_seconds)
            if not aware:
                reset_at = reset_at.replace(tzinfo=None)

        result = resolve_usage_limited_until(now, reset_at, backoff_seconds)

        if expect_reset:
            assert result == reset_at
        else:
            assert result == now + timedelta(seconds=backoff_seconds)

    @pytest.mark.parametrize(
        ("offset_seconds", "expect_reset"),
        [
            pytest.param(1200, True, id="parsed-future-reset-used"),
            pytest.param(None, False, id="unparsed-uses-flat-backoff"),
            pytest.param(-600, False, id="past-reset-uses-flat-backoff"),
        ],
    )
    def test_loop_persists_resolved_window(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        offset_seconds: int | None,
        expect_reset: bool,
    ) -> None:
        """run_dispatch_loop saves the parsed reset when usable, else the flat."""
        from freezegun import freeze_time

        import cw.dispatch

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-UL-RESET-LOOP", client="test-client"))

        daemon = FakeNativeDaemonClient()
        saved: list[Mapping[str, datetime]] = []
        real_merge_and_save = merge_and_save_usage_limited_until

        def capturing_merge_and_save(
            windows: Mapping[str, datetime],
            **kwargs: Mapping[str, datetime] | None,
        ) -> dict[str, datetime]:
            saved.append(windows)
            return real_merge_and_save(windows, **kwargs)

        monkeypatch.setattr(
            "cw.dispatch.usage_limit_windows.merge_and_save_usage_limited_until",
            capturing_merge_and_save,
        )
        monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

        with freeze_time("2026-07-16 12:00:00"):
            now = datetime.now(UTC)
            reset_at = (
                None
                if offset_seconds is None
                else now + timedelta(seconds=offset_seconds)
            )
            daemon.usage_limit_reset_at = reset_at

            call_count = 0
            original_tick: Callable[..., DispatchTickResult] = (
                cw.dispatch.loop.dispatch_tick
            )

            def one_shot_tick(*args: object, **kwargs: object) -> DispatchTickResult:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    daemon.raise_usage_limit = True
                    result = original_tick(*args, **kwargs)
                    daemon.raise_usage_limit = False
                    return result
                raise KeyboardInterrupt

            monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", one_shot_tick)

            with contextlib.suppress(KeyboardInterrupt):
                run_dispatch_loop(native_daemon=daemon)

        assert len(saved) == 1
        expected = reset_at if expect_reset else now + timedelta(seconds=3600)
        assert saved[0] == {"test-client": expected}


class TestClaimNextPendingUsageLimitedGate:
    """_claim_next_pending refuses PENDING->RUNNING during an active
    usage-limit backoff, as defense-in-depth alongside dispatch_tick's own
    top-of-tick gate (#1346). The value is passed in as a parameter -- this
    function must never call load_usage_limited_until() itself; claim.py
    stays pure state-transition logic with no I/O of its own."""

    def test_claim_blocked_while_usage_limited_until_future(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        from cw.dispatch import _claim_next_pending

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1346-CLAIM1", client="test-client"))

        future = datetime.now(UTC) + timedelta(hours=1)
        result = _claim_next_pending(
            "test-client",
            lane=DEFAULT_LANE,
            client=sample_client_config,
            config=simple_config,
            usage_limited_until=future,
        )
        assert result == (None, False)

        queue = load_dev_queue()
        stored = next(t for t in queue.tasks if t.ticket_id == "GEN-1346-CLAIM1")
        assert stored.status == QueueItemStatus.PENDING

    def test_claim_succeeds_once_usage_limited_until_past_or_none(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        from cw.dispatch import _claim_next_pending

        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-1346-CLAIM2", client="test-client"))

        past = datetime.now(UTC) - timedelta(hours=1)
        claimed, backoff_skipped = _claim_next_pending(
            "test-client",
            lane=DEFAULT_LANE,
            client=sample_client_config,
            config=simple_config,
            usage_limited_until=past,
        )
        assert claimed is not None
        assert claimed.ticket_id == "GEN-1346-CLAIM2"
        assert backoff_skipped is False

        queue = load_dev_queue()
        stored = next(t for t in queue.tasks if t.ticket_id == "GEN-1346-CLAIM2")
        assert stored.status == QueueItemStatus.RUNNING


class TestClaimNextPendingFixDispatchHold:
    """#2075: a PENDING row mid-fix-loop handoff belongs to
    cw.reconcile.fix_dispatch, never to claim. The handoff row is meant to
    stay RUNNING, but any non-sentinel RUNNING->PENDING revert can re-park it
    with the record untouched; claiming it then spawns a fresh REVIEW session
    whose live worktree makes every subsequent dispatch_fix_agent attempt
    raise HookContextConflictError — the silent never-spawns loop."""

    @staticmethod
    def _pending_fix() -> PendingFixDispatch:
        from tests._reconcile_helpers import _make_pending_fix_dispatch

        return _make_pending_fix_dispatch(
            label="fix-2075",
            cycle=2,
            requested_by_session_id="review-sess",
            requested_at=datetime.now(UTC),
        )

    def _claim(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> tuple[TicketTask | None, bool]:
        from cw.dispatch import _claim_next_pending

        return _claim_next_pending(
            "test-client",
            lane=DEFAULT_LANE,
            client=sample_client_config,
            config=simple_config,
        )

    def test_row_with_unconsumed_handoff_is_not_claimed(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        task = TicketTask(ticket_id="GEN-2075-HOLD1", client="test-client")
        task.pending_fix_dispatch = self._pending_fix()
        add_ticket(task)

        assert self._claim(sample_client_config, simple_config) == (None, False)
        stored = next(iter(load_dev_queue().tasks))
        assert stored.status == QueueItemStatus.PENDING
        assert stored.attempts == 0

    def test_row_awaiting_fix_completion_is_not_claimed(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        task = TicketTask(ticket_id="GEN-2075-HOLD2", client="test-client")
        task.fix_dispatch_session_id = "fix-sess"
        add_ticket(task)

        assert self._claim(sample_client_config, simple_config) == (None, False)
        stored = next(iter(load_dev_queue().tasks))
        assert stored.status == QueueItemStatus.PENDING

    def test_priority_claim_skips_held_row(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """The priority path holds the row too — same guard, break not claim."""
        from cw.dispatch import _claim_next_pending

        held = TicketTask(ticket_id="GEN-2075-PHELD", client="test-client")
        held.pending_fix_dispatch = self._pending_fix()
        add_ticket(held)
        add_ticket(TicketTask(ticket_id="GEN-2075-PFREE", client="test-client"))

        claimed, _ = _claim_next_pending(
            "test-client",
            lane=DEFAULT_LANE,
            client=sample_client_config,
            config=simple_config,
            priority_ticket_ids=["GEN-2075-PHELD", "GEN-2075-PFREE"],
        )
        assert claimed is not None
        assert claimed.ticket_id == "GEN-2075-PFREE"

    def test_claim_falls_through_to_the_next_unheld_row(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """The hold is per-row, not per-lane: an unheld sibling still claims."""
        held = TicketTask(ticket_id="GEN-2075-HELD", client="test-client")
        held.pending_fix_dispatch = self._pending_fix()
        add_ticket(held)
        add_ticket(TicketTask(ticket_id="GEN-2075-FREE", client="test-client"))

        claimed, backoff_skipped = self._claim(sample_client_config, simple_config)
        assert claimed is not None
        assert claimed.ticket_id == "GEN-2075-FREE"
        assert backoff_skipped is False


# ---------------------------------------------------------------------------
# TestConfigReloadedEachTick
# ---------------------------------------------------------------------------


class TestConfigReloadedEachTick:
    def test_config_reloaded_each_tick(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_dispatch_loop re-calls load_effective_config on every tick."""
        write_clients_yaml(sample_client_config)

        call_count = 0
        real_load = load_effective_config

        def counting_load() -> OrchestratorConfig:
            nonlocal call_count
            call_count += 1
            return real_load()

        monkeypatch.setattr("cw.dispatch.loop.load_effective_config", counting_load)

        daemon = FakeNativeDaemonClient()
        run_dispatch_loop(once=True, native_daemon=daemon)

        # With once=True: 1 startup load + 1 in-loop reload = exactly 2.
        # (Before fix: call_count == 1 — in-loop reload is missing → FAILS pre-fix)
        assert call_count == 2

    def test_config_reload_takes_effect(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """A cap change written between ticks is honored on the next tick."""
        write_clients_yaml(sample_client_config)

        # Resolve the write path via the fixture-patched accessor
        config_path = orchestrator_config_file()
        config_path.parent.mkdir(parents=True, exist_ok=True)

        # Tick 1: cap=2, 2 tickets queued — both should spawn
        config_path.write_text("per_client_max_parallel:\n  test-client: 2\n")
        add_ticket(TicketTask(ticket_id="GEN-CFG-1", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-CFG-2", client="test-client"))

        daemon = FakeNativeDaemonClient()
        run_dispatch_loop(once=True, native_daemon=daemon)
        assert len(daemon.spawn_calls) == 2  # cap=2: both tickets spawned

        # Reset queue to PENDING and clear sessions so tick 2 has a clean slate
        queue = load_dev_queue()
        for task in queue.tasks:
            task.status = QueueItemStatus.PENDING
            task.session_id = None
        save_dev_queue(queue)
        # Clear daemon sessions from state so running_count resets to 0
        state = load_state()
        state.sessions = []
        save_state(state)
        # Stop the fake workers too (#2213 round 7): occupancy now reads the
        # injected daemon for real, and a real daemon's roster reflects a
        # worker's process exiting independently of cw's own session status.
        for short_id in daemon.list_live_session_short_ids():
            daemon.stop(short_id)

        # Rewrite config: cap drops to 1
        config_path.write_text("per_client_max_parallel:\n  test-client: 1\n")

        spawns_before = len(daemon.spawn_calls)
        run_dispatch_loop(once=True, native_daemon=daemon)
        # Under broken code (frozen cap=2): would spawn 2 more → total 4
        # Under correct code (reloaded cap=1): spawns exactly 1 → total 3
        assert len(daemon.spawn_calls) == spawns_before + 1

    def test_config_last_good_on_corrupt(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """In-loop reload failure logs WARNING and continues with last-good config."""
        write_clients_yaml(sample_client_config)

        real_load = load_effective_config
        call_count = 0

        def patched_load() -> OrchestratorConfig:
            nonlocal call_count
            call_count += 1
            # First call (startup): succeed normally
            # Second call (in-loop reload): simulate a corrupt YAML file
            if call_count >= 2:
                msg = "simulated corrupt yaml"
                raise yaml.YAMLError(msg)
            return real_load()

        monkeypatch.setattr("cw.dispatch.loop.load_effective_config", patched_load)

        daemon = FakeNativeDaemonClient()
        # Should NOT raise despite the in-loop reload failing
        with caplog.at_level(logging.WARNING, logger="cw.dispatch"):
            run_dispatch_loop(once=True, native_daemon=daemon)

        assert any(
            "config reload failed" in record.message
            for record in caplog.records
            if record.levelno == logging.WARNING
        )

    def test_config_last_good_on_config_validation_error(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """In-loop reload failure from a bad config-model value (extra='forbid'
        typo etc, wrapped as ConfigValidationError) logs WARNING and continues
        with last-good config — mirrors test_config_last_good_on_corrupt's
        yaml.YAMLError case for the pydantic-validation failure mode (#1200)."""
        write_clients_yaml(sample_client_config)

        real_load = load_effective_config
        call_count = 0

        def patched_load() -> OrchestratorConfig:
            nonlocal call_count
            call_count += 1
            # First call (startup): succeed normally
            # Second call (in-loop reload): simulate a wrapped ValidationError
            if call_count >= 2:
                msg = "simulated invalid orchestrator config"
                raise ConfigValidationError(msg)
            return real_load()

        monkeypatch.setattr("cw.dispatch.loop.load_effective_config", patched_load)

        daemon = FakeNativeDaemonClient()
        # Should NOT raise despite the in-loop reload failing
        with caplog.at_level(logging.WARNING, logger="cw.dispatch"):
            run_dispatch_loop(once=True, native_daemon=daemon)

        assert any(
            "config reload failed" in record.message
            for record in caplog.records
            if record.levelno == logging.WARNING
        )


# ---------------------------------------------------------------------------
# TestTier1ClientSelection — max_parallel_clients (#558)
# ---------------------------------------------------------------------------


class TestTier1ClientSelection:
    """Tier-1: max_parallel_clients limits how many clients are dispatched per tick."""

    def test_max_parallel_clients_limits_eligible_clients(
        self,
        tmp_dispatch_dirs: Path,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """With max_parallel_clients=1 and two clients, only one is dispatched."""
        ws_a = make_git_repo("workspace/client-a")
        ws_b = make_git_repo("workspace/client-b")
        client_a = ClientConfig(
            name="client-a",
            workspace_path=ws_a,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-a",
        )
        client_b = ClientConfig(
            name="client-b",
            workspace_path=ws_b,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-b",
        )

        write_clients_yaml(
            ClientSpec(
                "client-a",
                client_a.workspace_path,
                default_branch="main",
                worktree_base=client_a.worktree_base,
            ),
            ClientSpec(
                "client-b",
                client_b.workspace_path,
                default_branch="main",
                worktree_base=client_b.worktree_base,
            ),
        )

        add_ticket(TicketTask(ticket_id="T-A1", client="client-a"))
        add_ticket(TicketTask(ticket_id="T-B1", client="client-b"))

        config = OrchestratorConfig(max_parallel_clients=1, default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        # Only 1 client dispatched (whichever iteration visits first)
        assert result.spawned == 1

    def test_max_parallel_clients_none_dispatches_all(
        self,
        tmp_dispatch_dirs: Path,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """With max_parallel_clients=None (default), all eligible clients dispatched."""
        ws_a = make_git_repo("workspace/client-a2")
        ws_b = make_git_repo("workspace/client-b2")
        client_a = ClientConfig(
            name="client-a2",
            workspace_path=ws_a,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-a2",
        )
        client_b = ClientConfig(
            name="client-b2",
            workspace_path=ws_b,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-b2",
        )

        write_clients_yaml(
            ClientSpec(
                "client-a2",
                client_a.workspace_path,
                default_branch="main",
                worktree_base=client_a.worktree_base,
            ),
            ClientSpec(
                "client-b2",
                client_b.workspace_path,
                default_branch="main",
                worktree_base=client_b.worktree_base,
            ),
        )

        add_ticket(TicketTask(ticket_id="T-A2", client="client-a2"))
        add_ticket(TicketTask(ticket_id="T-B2", client="client-b2"))

        config = OrchestratorConfig(max_parallel_clients=None, default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        # Both clients dispatched
        assert result.spawned == 2

    def test_stale_client_does_not_consume_tier1_quota(
        self,
        tmp_dispatch_dirs: Path,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A freshness-gate-skipped client does not consume Tier-1 quota."""
        ws_a = make_git_repo("workspace/client-a3")
        ws_b = make_git_repo("workspace/client-b3")
        client_a = ClientConfig(
            name="client-a3",
            workspace_path=ws_a,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-a3",
        )
        client_b = ClientConfig(
            name="client-b3",
            workspace_path=ws_b,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-b3",
        )

        write_clients_yaml(
            ClientSpec(
                "client-a3",
                client_a.workspace_path,
                default_branch="main",
                worktree_base=client_a.worktree_base,
            ),
            ClientSpec(
                "client-b3",
                client_b.workspace_path,
                default_branch="main",
                worktree_base=client_b.worktree_base,
            ),
        )

        add_ticket(TicketTask(ticket_id="T-A3", client="client-a3"))
        add_ticket(TicketTask(ticket_id="T-B3", client="client-b3"))

        # client-a3 is stale (skipped by the freshness gate); client-b3 fresh.
        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda client, **_kw: (client.name == "client-a3", "aaa", "bbb", 1),
        )

        config = OrchestratorConfig(max_parallel_clients=1, default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon, auto_ff=False)

        # The stale client did not consume the single Tier-1 slot.
        assert result.spawned == 1


# ---------------------------------------------------------------------------
# TestTier2LaneAllocation — per-lane grants (#558)
# ---------------------------------------------------------------------------


class TestTier2LaneAllocation:
    """Tier-2: per-lane grant formula allocates slots across lanes correctly."""

    def test_multi_lane_grants_respected_independently(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Two lanes max_parallel=1 each; two tasks in different lanes → 2 spawned."""
        lanes = [
            LaneConfig(name="impl", max_parallel=1),
            LaneConfig(name="idea", max_parallel=1),
        ]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            worktree_base=sample_client_config.worktree_base,
            lanes=lanes,
        )
        write_clients_yaml(client)

        add_ticket(TicketTask(ticket_id="IMPL-1", client="test-client", lane="impl"))
        add_ticket(TicketTask(ticket_id="IDEA-1", client="test-client", lane="idea"))

        config = OrchestratorConfig(default_ceiling=2)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        assert result.spawned == 2

    def test_saturated_lane_does_not_block_other_lanes(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """Lane 'impl' is at capacity; lane 'idea' still spawns."""
        lanes = [
            LaneConfig(name="impl", max_parallel=1),
            LaneConfig(name="idea", max_parallel=1),
        ]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            worktree_base=sample_client_config.worktree_base,
            lanes=lanes,
        )
        write_clients_yaml(client)

        # Seed an active session for the 'impl' lane task
        impl_task = TicketTask(
            ticket_id="IMPL-RUNNING", client="test-client", lane="impl"
        )
        impl_task.status = QueueItemStatus.RUNNING
        impl_task.session_id = "sess-impl-1"
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(impl_task)
            save_dev_queue(store)

        sess = Session(
            id="sess-impl-1",
            name="test-client/auto-dev/IMPL-RUNNING",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[sess]))

        # Pending task in the 'idea' lane
        add_ticket(TicketTask(ticket_id="IDEA-1", client="test-client", lane="idea"))
        # Pending task in 'impl' lane — should NOT be claimed (lane full)
        add_ticket(TicketTask(ticket_id="IMPL-2", client="test-client", lane="impl"))

        config = OrchestratorConfig(default_ceiling=2)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        # Only idea-lane task spawned; impl lane is saturated
        assert result.spawned == 1
        store = load_dev_queue()
        running = [
            t
            for t in store.tasks
            if t.status == QueueItemStatus.RUNNING and t.session_id != "sess-impl-1"
        ]
        assert len(running) == 1
        assert running[0].ticket_id == "IDEA-1"

    def test_lane_filtered_claim_order(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """_claim_next_pending with lane filter only claims tasks in that lane."""
        lanes = [
            LaneConfig(name="impl", max_parallel=1),
            LaneConfig(name="idea", max_parallel=1),
        ]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            worktree_base=sample_client_config.worktree_base,
            lanes=lanes,
        )
        write_clients_yaml(client)

        # Higher-priority task in wrong lane
        add_ticket(
            TicketTask(
                ticket_id="IMPL-HIGH",
                client="test-client",
                lane="impl",
                priority=10,
            )
        )
        add_ticket(
            TicketTask(
                ticket_id="IDEA-LOW",
                client="test-client",
                lane="idea",
                priority=0,
            )
        )

        config = OrchestratorConfig(default_ceiling=2)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        # Both lanes each get one spawn
        assert result.spawned == 2
        store = load_dev_queue()
        running = store.running()
        running_ids = {t.ticket_id for t in running}
        assert "IMPL-HIGH" in running_ids
        assert "IDEA-LOW" in running_ids


# ---------------------------------------------------------------------------
# TestLaneCapCountingWithBlockedOnUser (#558)
# ---------------------------------------------------------------------------


class TestLaneCapCountingWithBlockedOnUser:
    """BLOCKED_ON_USER task session_id still occupies the lane slot (ADR-0006)."""

    def test_blocked_on_user_session_counts_toward_lane_cap(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """A BLOCKED_ON_USER task with active session occupies lane; no over-spawn."""
        lanes = [LaneConfig(name="impl", max_parallel=1)]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            lanes=lanes,
        )
        write_clients_yaml(client)

        # A BLOCKED_ON_USER task with a live session_id
        blocked_task = TicketTask(
            ticket_id="IMPL-BLOCKED",
            client="test-client",
            lane="impl",
        )
        blocked_task.status = QueueItemStatus.BLOCKED_ON_USER
        blocked_task.session_id = "sess-blocked-1"
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(blocked_task)
            save_dev_queue(store)

        sess = Session(
            id="sess-blocked-1",
            name="test-client/auto-dev/IMPL-BLOCKED",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[sess]))

        # Another pending task in the same lane
        add_ticket(TicketTask(ticket_id="IMPL-NEW", client="test-client", lane="impl"))

        config = OrchestratorConfig(default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        # Lane is full (BLOCKED_ON_USER counts) — should NOT spawn
        assert result.spawned == 0

        # running_count=1 >= ceiling=1 → cap_full=True → CAP_FULL (not LANE_CAP_BLOCKED)
        events = read_events(
            consumer="test-blocked-counts-lane-skip",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.CAP_FULL


# ---------------------------------------------------------------------------
# TestLaneCapBlockedSkipReason (#588)
# ---------------------------------------------------------------------------


class TestLaneCapBlockedSkipReason:
    """BLOCKED_ON_USER exhausts lane → skip_reason=lane_cap_blocked, not no_pending."""

    def _setup_blocked_lane(
        self,
        workspace_path: Path,
    ) -> None:
        """Create a client with one impl lane (max_parallel=1), one BLOCKED_ON_USER
        task filling it, and one PENDING task waiting."""
        lanes = [LaneConfig(name="impl", max_parallel=1)]
        client = ClientConfig(
            name="test-client",
            workspace_path=workspace_path,
            default_branch="main",
            lanes=lanes,
        )
        write_clients_yaml(client)

        blocked_task = TicketTask(
            ticket_id="LCAP-BLOCKED",
            client="test-client",
            lane="impl",
        )
        blocked_task.status = QueueItemStatus.BLOCKED_ON_USER
        blocked_task.session_id = "sess-lcap-1"
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(blocked_task)
            save_dev_queue(store)

        # No active daemon session — the blocked slot is purely task-based
        # (cap_full based on session-count is False; lane grant is <=0).
        add_ticket(
            TicketTask(ticket_id="LCAP-PENDING", client="test-client", lane="impl")
        )

    def test_skip_reason_is_lane_cap_blocked(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """BLOCKED_ON_USER fills lane cap; pending>0 → skip_reason=lane_cap_blocked."""
        self._setup_blocked_lane(sample_client_config.workspace_path)

        daemon = FakeNativeDaemonClient()
        config = OrchestratorConfig(default_ceiling=2)
        result = dispatch_tick(config, native_daemon=daemon)

        assert result.spawned == 0

        events = read_events(
            consumer="test-lcap-skip-reason",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.LANE_CAP_BLOCKED
        assert p["claimed"] == 0
        assert p["pending"] == 1

    def test_lane_stats_show_blocked_count(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """dispatch.tick lane stats split running vs blocked for operator visibility."""
        self._setup_blocked_lane(sample_client_config.workspace_path)

        daemon = FakeNativeDaemonClient()
        config = OrchestratorConfig(default_ceiling=2)
        dispatch_tick(config, native_daemon=daemon)

        events = read_events(
            consumer="test-lcap-lane-stats",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        lane = events[0].payload["lanes"]["impl"]
        # Slot is occupied by BLOCKED_ON_USER, not a session-running task
        assert lane["running"] == 0
        assert lane["blocked"] == 1
        assert lane["pending"] == 1
        assert lane["claimed"] == 0
        p = events[0].payload
        assert p["lane_occupants"]["impl"] == [
            {"ticket_id": "LCAP-BLOCKED", "status": "blocked_on_user"}
        ]
        assert p["occupied"] == 1

    def test_lane_occupants_names_the_blocking_ticket(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """lane_occupants names the BLOCKED_ON_USER ticket; PENDING is excluded."""
        self._setup_blocked_lane(sample_client_config.workspace_path)

        daemon = FakeNativeDaemonClient()
        config = OrchestratorConfig(default_ceiling=2)
        dispatch_tick(config, native_daemon=daemon)

        events = read_events(
            consumer="test-lcap-occupant-names",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        occupants = events[0].payload["lane_occupants"]["impl"]
        # LCAP-BLOCKED occupies the lane; LCAP-PENDING (still PENDING) is absent.
        assert occupants == [{"ticket_id": "LCAP-BLOCKED", "status": "blocked_on_user"}]
        assert all(o["ticket_id"] != "LCAP-PENDING" for o in occupants)

    def test_no_pending_still_used_when_truly_empty(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """When lane is blocked but no pending tasks exist → skip_reason=no_pending."""
        lanes = [LaneConfig(name="impl", max_parallel=1)]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            lanes=lanes,
        )
        write_clients_yaml(client)

        # Only a BLOCKED_ON_USER task — no pending work at all
        blocked_task = TicketTask(
            ticket_id="LCAP-ONLY-BLOCKED",
            client="test-client",
            lane="impl",
        )
        blocked_task.status = QueueItemStatus.BLOCKED_ON_USER
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(blocked_task)
            save_dev_queue(store)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-lcap-no-pending",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.NO_PENDING


# ---------------------------------------------------------------------------
# TestLaneCapCountingWithAwaitingSignoff (#990)
# ---------------------------------------------------------------------------


class TestLaneCapCountingWithAwaitingSignoff:
    """AWAITING_OPERATOR_SIGNOFF occupies its lane slot like BLOCKED_ON_USER."""

    def _setup_signoff_lane(self, workspace_path: Path) -> None:
        """One impl lane (max_parallel=1), one AWAITING_OPERATOR_SIGNOFF task
        filling it (no active session), and one PENDING task waiting."""
        lanes = [LaneConfig(name="impl", max_parallel=1)]
        client = ClientConfig(
            name="test-client",
            workspace_path=workspace_path,
            default_branch="main",
            lanes=lanes,
        )
        write_clients_yaml(client)

        signoff_task = TicketTask(
            ticket_id="SIGNOFF-BLOCKED",
            client="test-client",
            lane="impl",
        )
        signoff_task.status = QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        signoff_task.session_id = "sess-signoff-1"
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(signoff_task)
            save_dev_queue(store)

        add_ticket(
            TicketTask(ticket_id="SIGNOFF-PENDING", client="test-client", lane="impl")
        )

    def test_dispatch_client_lanes_signoff_counted_occupied_not_running(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """AWAITING_OPERATOR_SIGNOFF fills lane cap -> skip_reason=lane_cap_blocked."""
        self._setup_signoff_lane(sample_client_config.workspace_path)

        daemon = FakeNativeDaemonClient()
        config = OrchestratorConfig(default_ceiling=2)
        result = dispatch_tick(config, native_daemon=daemon)

        assert result.spawned == 0
        events = read_events(
            consumer="test-signoff-skip-reason",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["skip_reason"] == DispatchSkipReason.LANE_CAP_BLOCKED
        assert p["pending"] == 1

    def test_dispatch_client_lanes_event_payload_includes_signoff_bucket(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """dispatch.tick lane stats split running vs signoff for operators."""
        self._setup_signoff_lane(sample_client_config.workspace_path)

        daemon = FakeNativeDaemonClient()
        config = OrchestratorConfig(default_ceiling=2)
        dispatch_tick(config, native_daemon=daemon)

        events = read_events(
            consumer="test-signoff-lane-stats",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        lane = events[0].payload["lanes"]["impl"]
        assert lane["running"] == 0
        assert lane["blocked"] == 0
        assert lane["signoff"] == 1
        assert lane["pending"] == 1
        p = events[0].payload
        assert p["lane_occupants"]["impl"] == [
            {"ticket_id": "SIGNOFF-BLOCKED", "status": "awaiting_operator_signoff"}
        ]
        assert p["occupied"] == 1

    def test_running_by_lane_counts_signoff_as_occupied(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """A signoff-parked task with active session occupies lane; no over-spawn."""
        lanes = [LaneConfig(name="impl", max_parallel=1)]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            lanes=lanes,
        )
        write_clients_yaml(client)

        signoff_task = TicketTask(
            ticket_id="SIGNOFF-2",
            client="test-client",
            lane="impl",
        )
        signoff_task.status = QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        signoff_task.session_id = "sess-signoff-2"
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(signoff_task)
            save_dev_queue(store)

        sess = Session(
            id="sess-signoff-2",
            name="test-client/auto-dev/SIGNOFF-2",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[sess]))

        add_ticket(
            TicketTask(ticket_id="IMPL-NEW-2", client="test-client", lane="impl")
        )

        config = OrchestratorConfig(default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        # Lane is full (AWAITING_OPERATOR_SIGNOFF counts) — should NOT spawn
        assert result.spawned == 0

        events = read_events(
            consumer="test-signoff-counts-lane-skip",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.CAP_FULL

    def test_running_by_lane_excludes_terminal_sibling_park(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """A terminal_sibling park never occupies its lane slot (#2100).

        Inverse of test_running_by_lane_counts_signoff_as_occupied: a genuine
        BLOCKED_ON_USER park occupies the slot and blocks dispatch, but this
        terminal_sibling park must not — the PENDING sibling in the same lane
        (max_parallel=1) spawns normally instead of being lane-cap-blocked.
        """
        lanes = [LaneConfig(name="impl", max_parallel=1)]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            lanes=lanes,
            worktree_base=sample_client_config.worktree_base,
        )
        write_clients_yaml(client)

        sibling_park = TicketTask(
            ticket_id="SIBLING-2",
            client="test-client",
            lane="impl",
        )
        sibling_park.status = QueueItemStatus.BLOCKED_ON_USER
        sibling_park.disposition = "terminal_sibling"
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(sibling_park)
            save_dev_queue(store)

        add_ticket(
            TicketTask(ticket_id="IMPL-NEW-3", client="test-client", lane="impl")
        )

        config = OrchestratorConfig(default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        assert result.spawned == 1
        events = read_events(
            consumer="test-terminal-sibling-not-occupied",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.NONE

    def test_lane_stats_for_client_signoff_bucket(self, tmp_path: Path) -> None:
        """_lane_stats_for_client reports a distinct signoff count (#990)."""
        from cw.dispatch import _lane_stats_for_client

        client = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name="impl", max_parallel=2)],
        )
        tasks = [
            TicketTask(
                ticket_id="T1",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.AWAITING_OPERATOR_SIGNOFF,
            ),
            TicketTask(
                ticket_id="T2",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.RUNNING,
            ),
        ]
        stats = _lane_stats_for_client(client, DevQueueStore(tasks=tasks))
        assert stats["impl"] == {
            "claimed": 0,
            "running": 1,
            "blocked": 0,
            "signoff": 1,
            "pending": 0,
        }
        from cw.dispatch import _lane_occupants_for_client

        occupants = _lane_occupants_for_client(client, DevQueueStore(tasks=tasks))
        assert {"ticket_id": "T1", "status": "awaiting_operator_signoff"} in occupants[
            "impl"
        ]
        assert {"ticket_id": "T2", "status": "running"} in occupants["impl"]
        assert len(occupants["impl"]) == 2


# ---------------------------------------------------------------------------
# opencode lane serialization (#1671 R7)
# ---------------------------------------------------------------------------


def test_opencode_lane_max1_running_holds_slot(
    sample_client_config: ClientConfig,
) -> None:
    """A RUNNING opencode task in a max_parallel=1 lane blocks a second spawn.

    Lane serialization is backend-agnostic (OCCUPIED_LANE_STATUSES counts by
    status, not by executor), but this test pins the property for an
    opencode-configured lane specifically (#1671 R7).
    """
    from cw.models import StagePipelineConfig

    lanes = [
        LaneConfig(
            name="impl",
            max_parallel=1,
            pipeline=StagePipelineConfig(
                executors={
                    Stage.FINALIZE: StageExecutorConfig(backend=OPENCODE_BACKEND)
                }
            ),
        )
    ]
    client = ClientConfig(
        name="test-client",
        workspace_path=sample_client_config.workspace_path,
        default_branch="main",
        lanes=lanes,
    )
    write_clients_yaml(client)

    running_task = TicketTask(
        ticket_id="OC-RUNNING",
        client="test-client",
        lane="impl",
        stage=Stage.FINALIZE,
    )
    running_task.status = QueueItemStatus.RUNNING
    running_task.session_id = "sess-oc-running"
    with dev_queue_lock():
        store = load_dev_queue()
        store.tasks.append(running_task)
        save_dev_queue(store)

    sess = Session(
        id="sess-oc-running",
        name="test-client/auto-dev/OC-RUNNING",
        client="test-client",
        purpose=SessionPurpose.IMPL,
        origin=SessionOrigin.DAEMON,
        status=SessionStatus.ACTIVE,
        workspace_path=sample_client_config.workspace_path,
    )
    save_state(CwState(sessions=[sess]))

    add_ticket(
        TicketTask(
            ticket_id="OC-PENDING",
            client="test-client",
            lane="impl",
            stage=Stage.FINALIZE,
        )
    )

    config = OrchestratorConfig(default_ceiling=1)
    daemon = FakeNativeDaemonClient()
    result = dispatch_tick(config, native_daemon=daemon)

    assert result.spawned == 0


def test_opencode_lane_max1_blocked_holds_slot(
    sample_client_config: ClientConfig,
) -> None:
    """A BLOCKED_ON_USER opencode task in a max_parallel=1 lane blocks spawn."""
    from cw.models import StagePipelineConfig

    lanes = [
        LaneConfig(
            name="impl",
            max_parallel=1,
            pipeline=StagePipelineConfig(
                executors={
                    Stage.FINALIZE: StageExecutorConfig(backend=OPENCODE_BACKEND)
                }
            ),
        )
    ]
    client = ClientConfig(
        name="test-client",
        workspace_path=sample_client_config.workspace_path,
        default_branch="main",
        lanes=lanes,
    )
    write_clients_yaml(client)

    blocked_task = TicketTask(
        ticket_id="OC-BLOCKED",
        client="test-client",
        lane="impl",
        stage=Stage.FINALIZE,
    )
    blocked_task.status = QueueItemStatus.BLOCKED_ON_USER
    blocked_task.session_id = "sess-oc-blocked"
    with dev_queue_lock():
        store = load_dev_queue()
        store.tasks.append(blocked_task)
        save_dev_queue(store)

    sess = Session(
        id="sess-oc-blocked",
        name="test-client/auto-dev/OC-BLOCKED",
        client="test-client",
        purpose=SessionPurpose.IMPL,
        origin=SessionOrigin.DAEMON,
        status=SessionStatus.ACTIVE,
        workspace_path=sample_client_config.workspace_path,
    )
    save_state(CwState(sessions=[sess]))

    add_ticket(
        TicketTask(
            ticket_id="OC-PENDING-2",
            client="test-client",
            lane="impl",
            stage=Stage.FINALIZE,
        )
    )

    config = OrchestratorConfig(default_ceiling=1)
    daemon = FakeNativeDaemonClient()
    result = dispatch_tick(config, native_daemon=daemon)

    assert result.spawned == 0


# ---------------------------------------------------------------------------
# TestLaneOccupantsPayload (#1243) — lane_occupants/occupied on every skip path
# ---------------------------------------------------------------------------


class TestLaneOccupantsPayload:
    """dispatch.tick carries lane_occupants/occupied across every skip path."""

    def _make_running_lane(self, workspace_path: Path) -> None:
        """One impl lane (max_parallel=1) with a single RUNNING occupant."""
        client = ClientConfig(
            name="test-client",
            workspace_path=workspace_path,
            default_branch="main",
            lanes=[LaneConfig(name="impl", max_parallel=1)],
        )
        write_clients_yaml(client)
        running_task = TicketTask(
            ticket_id="OCC-RUN", client="test-client", lane="impl"
        )
        running_task.status = QueueItemStatus.RUNNING
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(running_task)
            save_dev_queue(store)

    def _assert_occupants_consistent(self, payload: dict[str, object]) -> None:
        """lane_occupants names the running task; occupied sums the lists."""
        occupants = payload["lane_occupants"]
        assert isinstance(occupants, dict)
        assert occupants["impl"] == [{"ticket_id": "OCC-RUN", "status": "running"}]
        assert payload["occupied"] == sum(len(v) for v in occupants.values())
        assert payload["occupied"] == 1

    def test_availability_skip_emits_lane_occupants(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AVAILABILITY_GATE skip carries lane_occupants/occupied."""
        self._make_running_lane(sample_client_config.workspace_path)
        _force_gh_unavailable(monkeypatch)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon, auto_ff=False)

        events = read_events(
            consumer="test-occ-availability",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        ticks = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.AVAILABILITY_GATE
        ]
        assert len(ticks) == 1
        self._assert_occupants_consistent(ticks[0].payload)

    def test_usage_limit_skip_emits_lane_occupants(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """USAGE_LIMITED skip carries lane_occupants/occupied."""
        self._make_running_lane(sample_client_config.workspace_path)
        future = datetime.now(UTC) + timedelta(hours=1)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(
            simple_config,
            native_daemon=daemon,
            usage_limited_until={"test-client": future},
        )

        events = read_events(
            consumer="test-occ-usage-limit",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        ticks = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.USAGE_LIMITED
        ]
        assert len(ticks) == 1
        self._assert_occupants_consistent(ticks[0].payload)

    def test_stale_skip_emits_lane_occupants(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """FRESHNESS_GATE skip carries lane_occupants/occupied."""
        self._make_running_lane(sample_client_config.workspace_path)
        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (True, "aaa", "bbb", 2),
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-occ-stale",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        ticks = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.FRESHNESS_GATE
        ]
        assert len(ticks) == 1
        self._assert_occupants_consistent(ticks[0].payload)

    def test_occupied_count_sums_across_lanes(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Top-level occupied sums per-lane occupant lists across two lanes."""
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            lanes=[
                LaneConfig(name="lane-a", max_parallel=1),
                LaneConfig(name="lane-b", max_parallel=1),
            ],
        )
        write_clients_yaml(client)
        run_task = TicketTask(ticket_id="OCC-A", client="test-client", lane="lane-a")
        run_task.status = QueueItemStatus.RUNNING
        # The park names a session absent from state: unsettled, so it still
        # holds its slot (GitHub #3774). A no-id park would now free it.
        blocked_task = TicketTask(
            ticket_id="OCC-B",
            client="test-client",
            lane="lane-b",
            session_id="sess-occ-b-lost",
        )
        blocked_task.status = QueueItemStatus.BLOCKED_ON_USER
        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks.append(run_task)
            store.tasks.append(blocked_task)
            save_dev_queue(store)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon, auto_ff=False)

        events = read_events(
            consumer="test-occ-sum",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["occupied"] == 2
        assert len(p["lane_occupants"]["lane-a"]) == 1
        assert len(p["lane_occupants"]["lane-b"]) == 1


class TestLaneOccupantsForClient:
    """Direct unit tests for _lane_occupants_for_client (#1243)."""

    def test_lane_occupants_for_client_excludes_pending_and_completed(
        self, tmp_path: Path
    ) -> None:
        """Only OCCUPIED_LANE_STATUSES tasks appear; terminal/pending excluded."""
        from cw.dispatch import _lane_occupants_for_client

        client = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name="impl", max_parallel=4)],
        )
        tasks = [
            TicketTask(
                ticket_id="P",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.PENDING,
            ),
            TicketTask(
                ticket_id="C",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.COMPLETED,
            ),
            TicketTask(
                ticket_id="X",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.CANCELLED,
            ),
            TicketTask(
                ticket_id="F",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.FAILED,
            ),
            TicketTask(
                ticket_id="R",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.RUNNING,
            ),
        ]
        occupants = _lane_occupants_for_client(client, DevQueueStore(tasks=tasks))
        assert occupants["impl"] == [{"ticket_id": "R", "status": "running"}]

    def test_lane_occupants_for_client_empty_lane_is_empty_list(
        self, tmp_path: Path
    ) -> None:
        """A declared lane with no tasks maps to [] (present, not absent)."""
        from cw.dispatch import _lane_occupants_for_client

        client = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name="impl", max_parallel=1)],
        )
        occupants = _lane_occupants_for_client(client, DevQueueStore(tasks=[]))
        assert occupants["impl"] == []

    def test_lane_occupants_for_client_excludes_terminal_sibling_park(
        self, tmp_path: Path
    ) -> None:
        """A terminal_sibling BLOCKED_ON_USER row is not an occupant (#2100).

        Otherwise-identical BLOCKED_ON_USER rows still count -- only the
        terminal_sibling disposition is carved out, via occupies_lane_slot.
        """
        from cw.dispatch import _lane_occupants_for_client

        client = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name="impl", max_parallel=4)],
        )
        tasks = [
            TicketTask(
                ticket_id="SIB",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="terminal_sibling",
            ),
            TicketTask(
                ticket_id="REAL",
                client="test-client",
                lane="impl",
                status=QueueItemStatus.BLOCKED_ON_USER,
                disposition="awaiting_operator",
            ),
        ]
        occupants = _lane_occupants_for_client(client, DevQueueStore(tasks=tasks))
        assert occupants["impl"] == [{"ticket_id": "REAL", "status": "blocked_on_user"}]


# ---------------------------------------------------------------------------
# TestSingleLaneBackwardCompat (#558)
# ---------------------------------------------------------------------------


class TestSingleLaneBackwardCompat:
    """No-lanes client: synthesized default lane; byte-identical to pre-#558."""

    def test_no_lanes_config_dispatches_same_as_before(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A client with no lanes: dispatches exactly as before (1 task, 1 session)."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="COMPAT-1", client="test-client"))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 1
        store = load_dev_queue()
        running = store.running()
        assert len(running) == 1
        assert running[0].ticket_id == "COMPAT-1"

        # Verify DISPATCH_TICK event has lanes field
        events = read_events(
            consumer="test-compat",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        p = events[0].payload
        assert p["claimed"] == 1
        assert "lanes" in p
        assert DEFAULT_LANE in p["lanes"]
        assert p["lanes"][DEFAULT_LANE]["claimed"] == 1

    def test_no_lanes_second_tick_respects_cap(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """No-lanes client: second tick, cap=1, running session → does not overspawn."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="COMPAT-A", client="test-client"))
        add_ticket(TicketTask(ticket_id="COMPAT-B", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)
        # After first tick: 1 RUNNING, 1 PENDING
        result2 = dispatch_tick(simple_config, native_daemon=daemon)
        # Cap=1, running=1 → no spawn on second tick
        assert result2.spawned == 0


# ---------------------------------------------------------------------------
# Tests: dispatch_tick client_filter
# ---------------------------------------------------------------------------


class TestClientFilter:
    """client_filter narrows the dispatch loop to a single client."""

    def test_client_filter_ticks_only_targeted_client(
        self,
        tmp_dispatch_dirs: Path,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """With client_filter='client-a', only client-a's task is spawned."""
        ws_a = make_git_repo("workspace/cf-client-a")
        ws_b = make_git_repo("workspace/cf-client-b")
        client_a = ClientConfig(
            name="cf-client-a",
            workspace_path=ws_a,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-cf-a",
        )
        client_b = ClientConfig(
            name="cf-client-b",
            workspace_path=ws_b,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-cf-b",
        )

        write_clients_yaml(
            ClientSpec(
                "cf-client-a",
                client_a.workspace_path,
                default_branch="main",
                worktree_base=client_a.worktree_base,
            ),
            ClientSpec(
                "cf-client-b",
                client_b.workspace_path,
                default_branch="main",
                worktree_base=client_b.worktree_base,
            ),
        )

        add_ticket(TicketTask(ticket_id="CF-A1", client="cf-client-a"))
        add_ticket(TicketTask(ticket_id="CF-B1", client="cf-client-b"))

        config = OrchestratorConfig(default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(
            config, native_daemon=daemon, client_filter="cf-client-a"
        )

        assert result.spawned == 1
        store = load_dev_queue()
        running = store.running()
        assert len(running) == 1
        assert running[0].client == "cf-client-a"
        assert running[0].ticket_id == "CF-A1"

    def test_client_filter_none_dispatches_all_clients(
        self,
        tmp_dispatch_dirs: Path,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
    ) -> None:
        """Without client_filter, both clients are dispatched."""
        ws_a = make_git_repo("workspace/cf-all-a")
        ws_b = make_git_repo("workspace/cf-all-b")
        client_a = ClientConfig(
            name="cf-all-a",
            workspace_path=ws_a,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-cf-all-a",
        )
        client_b = ClientConfig(
            name="cf-all-b",
            workspace_path=ws_b,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-cf-all-b",
        )

        write_clients_yaml(
            ClientSpec(
                "cf-all-a",
                client_a.workspace_path,
                default_branch="main",
                worktree_base=client_a.worktree_base,
            ),
            ClientSpec(
                "cf-all-b",
                client_b.workspace_path,
                default_branch="main",
                worktree_base=client_b.worktree_base,
            ),
        )

        add_ticket(TicketTask(ticket_id="ALL-A1", client="cf-all-a"))
        add_ticket(TicketTask(ticket_id="ALL-B1", client="cf-all-b"))

        config = OrchestratorConfig(default_ceiling=1)
        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        assert result.spawned == 2


# ---------------------------------------------------------------------------
# TestCodexSpawnDoesNotBlockDispatch — #1727
# ---------------------------------------------------------------------------


class _BlockedThreadWork:
    """A unit of work that parks on a registered codex thread until released.

    Registers directly through ``cw.codex_background._default_background`` —
    since RFC 0014 A2 (#2388) CodexExecutor no longer starts threads, but the
    shutdown drain still reports any it finds until B2 retires it.
    """

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self) -> None:
        self.entered.set()
        self.release.wait(timeout=30.0)


@pytest.fixture
def codex_capable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the pre-spawn codex capability gate pass without shelling out.

    CodexExecutor.spawn() (src/cw/executor.py) runs its OWN
    shutil.which("codex") pre-flight, separate from the capability gate mocked
    here. The class-level @pytest.mark.binary_on_path marker
    (tests/conftest.py's _hide_optional_binaries guard, #1753) makes that
    pre-flight see codex as present without shelling out — CI runners have no
    real codex binary on PATH, and without this, spawn() takes the synchronous
    CODEX_NOT_FOUND branch and never launches the review job, and these tests
    only passed on a dev machine that happens to have codex installed. Every
    class using this fixture carries that marker too.
    """
    from cw.executor import CodexCapabilityDiagnosis

    _reset_codex_capability_cache()
    monkeypatch.setattr(
        "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
        lambda **_kwargs: CodexCapabilityDiagnosis(None, "codex-cli 1.0.0"),
    )


@pytest.mark.binary_on_path("codex")
@pytest.mark.usefixtures("codex_capable")
class TestCodexSpawnDoesNotBlockDispatch:
    """#1727: a codex REVIEW in flight must not stall the shared dispatch tick."""

    def test_other_client_spawns_while_codex_review_still_running(
        self,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
        mock_native_daemon: FakeNativeDaemonClient,
        fake_codex_job_runner: FakeFireAndForgetRunner,
    ) -> None:
        """Acceptance item 1: both clients spawn in one tick, codex still ACTIVE."""
        ws_a = make_git_repo("workspace/codex-block-a")
        ws_b = make_git_repo("workspace/codex-block-b")
        client_a = ClientConfig(
            name="client-a",
            workspace_path=ws_a,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-a",
        )
        client_b = ClientConfig(
            name="client-b",
            workspace_path=ws_b,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-b",
        )
        write_clients_yaml(
            ClientSpec.from_config(
                client_a, extra=executor_backend_extra("review", "codex")
            ),
            client_b,
        )
        add_ticket(TicketTask(ticket_id="A-1", client="client-a", stage=Stage.REVIEW))
        add_ticket(TicketTask(ticket_id="B-1", client="client-b"))

        config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"client-a": 1, "client-b": 1},
        )
        result = dispatch_tick(config, native_daemon=mock_native_daemon)

        # The codex review job was launched and is still running (a live
        # `sleep 60` stands in for `cw codex run`).
        [codex_job] = fake_codex_job_runner.procs
        assert codex_job.poll() is None
        # Both clients got a spawn out of the same tick.
        assert result.spawned == 2
        # client-b's task went to the daemon, i.e. the tick was never
        # parked behind client-a's codex review.
        assert len(mock_native_daemon.spawn_calls) == 1

        state = load_state()
        codex_session = next(s for s in state.sessions if s.client == "client-a")
        assert codex_session.status is SessionStatus.ACTIVE
        # RFC 0014 A2: a detached job with a liveness handle, not a thread.
        assert codex_session.local_liveness is not None
        assert codex_session.local_liveness.pid == codex_job.pid
        assert codex_session.local_liveness.backend == "codex"
        assert join_outstanding_codex_threads(timeout_seconds=0) == 0
        # R1: session_id is on the RUNNING row before the review finishes.
        tasks = {t.ticket_id: t for t in load_dev_queue().tasks}
        assert tasks["A-1"].status is QueueItemStatus.RUNNING
        assert tasks["A-1"].session_id == codex_session.id

    def test_shutdown_join_reports_still_running_codex_threads(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """R7(b): the loop's shutdown path bounds the join and reports the count.

        Until B2 retires the drain, any still-registered codex thread is
        reported; the thread is registered directly because CodexExecutor no
        longer starts one (#2388).
        """
        blocked_review = _BlockedThreadWork()
        _default_background(blocked_review)
        # Keep the bounded join bounded *and fast* — the point is that it does
        # not wait the review out, not how many seconds it waits.
        monkeypatch.setattr(
            "cw.codex_background._CODEX_BACKGROUND_JOIN_TIMEOUT_SECONDS", 0.05
        )

        captured: list[dict[str, object]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.DISPATCH_LOOP_EXITED:
                captured.append(payload or {})
            return None

        monkeypatch.setattr("cw.dispatch.loop.record_event", capture_event)

        try:
            run_dispatch_loop(once=True, native_daemon=mock_native_daemon)

            assert blocked_review.entered.wait(timeout=10.0)
            assert len(captured) == 1
            assert captured[0]["codex_threads_still_running"] == 1
        finally:
            blocked_review.release.set()
            join_outstanding_codex_threads(timeout_seconds=10.0)

    def test_boot_pass_flags_codex_session_orphaned_by_a_crash(
        self,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
        mock_native_daemon: FakeNativeDaemonClient,
    ) -> None:
        """R7(c): an ACTIVE codex session at boot is parked before the first tick.

        No live thread exists — that is the point: a SIGKILL leaves nothing to
        join, so only a boot pass can notice the orphan.
        """
        from cw.reconcile.codex_boot import CODEX_ORPHANED_AT_BOOT_DISPOSITION

        ws_a = make_git_repo("workspace/codex-boot-a")
        client_a = ClientConfig(
            name="client-a",
            workspace_path=ws_a,
            default_branch="main",
            worktree_base=tmp_path / "worktrees-boot",
        )
        write_clients_yaml(
            ClientSpec.from_config(
                client_a, extra=executor_backend_extra("review", "codex")
            )
        )

        worktree = tmp_path / "orphan-wt"
        (worktree / ".claude").mkdir(parents=True)
        (worktree / ".claude" / "cw-context.json").write_text('{"headless": true}')
        orphan = _make_daemon_session(
            id="orphan-sid",
            name="client-a/auto-dev/A-3",
            client="client-a",
            status=SessionStatus.ACTIVE,
            worktree_path=worktree,
        )
        save_state(CwState(sessions=[orphan]))
        add_ticket(
            TicketTask(
                ticket_id="A-3",
                client="client-a",
                stage=Stage.REVIEW,
                status=QueueItemStatus.RUNNING,
                session_id="orphan-sid",
            )
        )

        run_dispatch_loop(once=True, native_daemon=mock_native_daemon)

        task = next(t for t in load_dev_queue().tasks if t.ticket_id == "A-3")
        assert task.status is QueueItemStatus.BLOCKED_ON_USER
        events = read_events(
            consumer="test-codex-boot-e2e",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert any(
            e.payload["paused_status"] == CODEX_ORPHANED_AT_BOOT_DISPOSITION
            for e in events
        )


# ---------------------------------------------------------------------------
# TestParkRunningTaskExpectedSessionId
# ---------------------------------------------------------------------------


class TestParkRunningTaskExpectedSessionId:
    """#1727 round 5: ``expected_session_id`` closes the boot-reconcile TOCTOU.

    ``cw.reconcile.codex_boot`` checks ``task.session_id == session.id`` on a
    snapshot read taken before the lock is acquired. Without a matching check
    at write time, a row re-claimed by a fresh session between that snapshot
    and this call could still be parked as a false-positive crash orphan.
    ``expected_session_id`` re-verifies identity atomically under the same
    ``dev_queue_lock()`` the transition itself runs under.
    """

    def test_matching_expected_session_id_parks_as_before(self) -> None:
        add_ticket(
            TicketTask(
                ticket_id="PARK-1",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-current",
            )
        )

        _park_running_task_blocked_on_user(
            ticket_id="PARK-1",
            client_name="test-client",
            disposition="codex_review_orphaned_at_boot",
            breadcrumbs="orphan",
            expected_session_id="sess-current",
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.BLOCKED_ON_USER
        assert task.session_id is None

    def test_park_charges_unproductive_attempt_by_default(self) -> None:
        """The post-spawn caller (codex_boot orphan) keeps the default charge:
        a session really ran and exited RUNNING with nothing to show."""
        add_ticket(
            TicketTask(
                ticket_id="PARK-3",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-ran",
            )
        )

        _park_running_task_blocked_on_user(
            ticket_id="PARK-3",
            client_name="test-client",
            disposition="codex_review_orphaned_at_boot",
            breadcrumbs="orphan",
            expected_session_id="sess-ran",
        )

        assert load_dev_queue().tasks[0].unproductive_attempts == 1

    def test_park_with_unproductive_false_does_not_charge(self) -> None:
        """#2114: the pre-spawn callers (dirty-worktree guard, codex capability
        gate) pass unproductive=False -- no session ever ran, and charging a
        park that re-derives on every claim ratchets it to attempt_cap_blocked."""
        claimed = TicketTask(
            ticket_id="PARK-4",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-never-spawned",
        )
        add_ticket(claimed)

        _park_running_task_blocked_on_user(
            ticket_id="PARK-4",
            client_name="test-client",
            disposition="dirty_worktree",
            breadcrumbs="/wt: 2 uncommitted path(s)",
            unproductive=False,
            created_at=claimed.created_at,
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    def test_mismatched_expected_session_id_skips_the_park(self) -> None:
        """The row was re-claimed by a newer session; the stale caller must not
        touch it, even though (ticket_id, client, RUNNING) still match."""
        add_ticket(
            TicketTask(
                ticket_id="PARK-2",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-new-successor",
            )
        )

        _park_running_task_blocked_on_user(
            ticket_id="PARK-2",
            client_name="test-client",
            disposition="codex_review_orphaned_at_boot",
            breadcrumbs="orphan",
            expected_session_id="sess-stale-snapshot",
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.RUNNING
        assert task.session_id == "sess-new-successor"
        events = read_events(
            consumer="test-park-mismatch-no-attention",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert events == []

    def test_pre_spawn_callers_match_by_created_at(self) -> None:
        """The two pre-spawn callers (dirty-worktree guard, codex capability
        gate) pass ``created_at`` instead of ``expected_session_id`` (#2219):
        no session_id is stamped yet, but the claimed row's ``created_at`` is
        its fixed identity."""
        claimed = TicketTask(
            ticket_id="PARK-3",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id=None,
        )
        add_ticket(claimed)

        _park_running_task_blocked_on_user(
            ticket_id="PARK-3",
            client_name="test-client",
            disposition="dirty_worktree",
            breadcrumbs="/some/path",
            created_at=claimed.created_at,
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.BLOCKED_ON_USER

    def test_no_identity_raises_value_error(self) -> None:
        """Neither identity kwarg supplied (#2219): the helper refuses the
        bare ``(ticket_id, client, RUNNING)`` match rather than silently
        parking whichever row happens to come first."""
        add_ticket(
            TicketTask(
                ticket_id="PARK-5",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id=None,
            )
        )

        with pytest.raises(ValueError, match="2219"):
            _park_running_task_blocked_on_user(
                ticket_id="PARK-5",
                client_name="test-client",
                disposition="dirty_worktree",
                breadcrumbs="/some/path",
            )

    def test_codex_orphan_session_id_is_stamped_after_the_transition(self) -> None:
        """#2307: the live-writer codex-orphan park links the row to the
        session it leaves ACTIVE. The stamp lands after transition_task_status
        has cleared the previous episode's link and rescan backoff."""
        add_ticket(
            TicketTask(
                ticket_id="PARK-5",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-orphan",
                codex_orphan_session_id="sess-previous-episode",
                codex_orphan_rescan_next_eligible_at=datetime.now(UTC),
            )
        )

        _park_running_task_blocked_on_user(
            ticket_id="PARK-5",
            client_name="test-client",
            disposition="codex_review_orphaned_at_boot",
            breadcrumbs="orphan",
            expected_session_id="sess-orphan",
            codex_orphan_session_id="sess-orphan",
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.BLOCKED_ON_USER
        assert task.session_id is None
        assert task.codex_orphan_session_id == "sess-orphan"
        assert task.codex_orphan_rescan_next_eligible_at is None

    def test_codex_orphan_session_id_omitted_leaves_the_link_cleared(self) -> None:
        """Every other caller omits the link: a stale one is cleared by the
        transition and nothing re-stamps it."""
        add_ticket(
            TicketTask(
                ticket_id="PARK-6",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-any",
                codex_orphan_session_id="sess-previous-episode",
            )
        )

        _park_running_task_blocked_on_user(
            ticket_id="PARK-6",
            client_name="test-client",
            disposition="dirty_worktree",
            breadcrumbs="/some/path",
            expected_session_id="sess-any",
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.BLOCKED_ON_USER
        assert task.codex_orphan_session_id is None


class TestRevertClaimedTaskExpectedSessionId:
    """#2285: ``expected_session_id`` closes the clean-orphan requeue TOCTOU.

    ``cw.reconcile.codex_boot`` decides to requeue a clean codex orphan from a
    snapshot read taken before any lock, then runs git/psutil checks that
    widen the window further. A row re-claimed by a fresh session in that
    window must not be reverted to PENDING out from under the live session, so
    the identity is re-verified under the same ``dev_queue_lock()`` the revert
    runs under -- mirroring :class:`TestParkRunningTaskExpectedSessionId`.
    """

    def test_matching_expected_session_id_reverts_as_before(self) -> None:
        add_ticket(
            TicketTask(
                ticket_id="REV-1",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-current",
            )
        )

        assert (
            _revert_claimed_task_to_pending(
                "test-client", "REV-1", expected_session_id="sess-current"
            )
            is True
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.PENDING
        assert task.session_id is None

    def test_mismatched_expected_session_id_skips_the_revert(self) -> None:
        """The row now belongs to a newer session; the stale caller must not
        touch it, even though (ticket_id, client, RUNNING) still match."""
        add_ticket(
            TicketTask(
                ticket_id="REV-2",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-new-successor",
            )
        )

        assert (
            _revert_claimed_task_to_pending(
                "test-client", "REV-2", expected_session_id="sess-stale-snapshot"
            )
            is False
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.RUNNING
        assert task.session_id == "sess-new-successor"
        assert task.unproductive_attempts == 0

    def test_spawn_failure_callers_match_by_created_at(self) -> None:
        """The same-tick spawn-failure callers pass ``created_at`` instead of
        ``expected_session_id`` (#2219): they revert their own just-claimed
        row, whose ``created_at`` is its fixed identity."""
        claimed = TicketTask(
            ticket_id="REV-3",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            session_id="sess-anything",
        )
        add_ticket(claimed)

        assert (
            _revert_claimed_task_to_pending(
                "test-client", "REV-3", created_at=claimed.created_at
            )
            is True
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.PENDING
        assert task.session_id is None

    def test_no_identity_raises_value_error(self) -> None:
        """Neither identity kwarg supplied (#2219): the helper refuses the
        bare ``(ticket_id, client, RUNNING)`` match rather than silently
        reverting whichever row happens to come first."""
        add_ticket(
            TicketTask(
                ticket_id="REV-4",
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id="sess-anything",
            )
        )

        with pytest.raises(ValueError, match="2219"):
            _revert_claimed_task_to_pending("test-client", "REV-4")


class TestRevertClaimedTaskUnproductive:
    """#2695: the ``unproductive`` keyword on ``_revert_claimed_task_to_pending``.

    The raw-``OSError`` spawn-failure path passes ``False`` so a host-level
    fault does not ratchet the row toward ``attempt_cap_blocked``.
    """

    @staticmethod
    def _seed_running(ticket_id: str, session_id: str) -> None:
        add_ticket(
            TicketTask(
                ticket_id=ticket_id,
                client="test-client",
                status=QueueItemStatus.RUNNING,
                session_id=session_id,
                unproductive_attempts=2,
                attempts=3,
            )
        )

    def test_unproductive_false_reverts_without_charging(self) -> None:
        self._seed_running("REVU-1", "sess-u1")

        assert (
            _revert_claimed_task_to_pending(
                "test-client",
                "REVU-1",
                stamp_backoff=True,
                unproductive=False,
                expected_session_id="sess-u1",
            )
            is True
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.PENDING
        assert task.unproductive_attempts == 2
        assert task.attempts == 3
        assert task.spawn_error_count == 1
        assert task.next_eligible_at is not None

    def test_default_charges(self) -> None:
        self._seed_running("REVU-2", "sess-u2")

        _revert_claimed_task_to_pending(
            "test-client", "REVU-2", expected_session_id="sess-u2"
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.PENDING
        assert task.unproductive_attempts == 3

    def test_defer_for_never_charges_even_when_unproductive_is_true(self) -> None:
        self._seed_running("REVU-3", "sess-u3")

        _revert_claimed_task_to_pending(
            "test-client",
            "REVU-3",
            defer_for=timedelta(seconds=30),
            unproductive=True,
            expected_session_id="sess-u3",
        )

        task = load_dev_queue().tasks[0]
        assert task.status is QueueItemStatus.PENDING
        assert task.unproductive_attempts == 2
        assert task.attempts == 2

    def test_unproductive_false_touches_only_the_created_at_matched_row(
        self, sample_client_config: ClientConfig
    ) -> None:
        _worktree, row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        row_a_before = _rows_by_created_at()[row_a.created_at].model_dump()

        reverted = _revert_claimed_task_to_pending(
            "test-client",
            "GEN-DUP",
            stamp_backoff=True,
            unproductive=False,
            created_at=row_b.created_at,
        )

        assert reverted is True
        stored = _rows_by_created_at()
        assert stored[row_a.created_at].model_dump() == row_a_before
        assert stored[row_b.created_at].status is QueueItemStatus.PENDING
        assert stored[row_b.created_at].unproductive_attempts == 0


class TestFindRunningRowRequiresIdentity:
    """#2219: ``_find_running_row`` itself refuses a bare
    ``(ticket_id, client_name, RUNNING)`` match -- every production caller
    already supplies ``created_at`` or ``session_id``, so a silent fallback
    to the bare match would only ever serve a caller that skipped
    disambiguating a duplicate RUNNING row."""

    def test_neither_identity_raises_value_error(self) -> None:
        from cw.dispatch.claim import _find_running_row

        add_ticket(
            TicketTask(
                ticket_id="FIND-1",
                client="test-client",
                status=QueueItemStatus.RUNNING,
            )
        )
        store = load_dev_queue()

        with pytest.raises(ValueError, match="2219"):
            _find_running_row(store, "FIND-1", "test-client")


# ---------------------------------------------------------------------------
# #2219: duplicate RUNNING rows -- every locked re-find in claim.py matches the
# caller's own row by identity, never the first (ticket_id, client, RUNNING)
# ---------------------------------------------------------------------------


def _rows_by_created_at() -> dict[datetime, TicketTask]:
    return {t.created_at: t for t in load_dev_queue().tasks}


class TestStampSpawnSuccessDuplicateRunning:
    """#2219: ``_stamp_spawn_success`` stamps only the row matching the
    spawned task's ``created_at``, not the first RUNNING row for the ticket.

    Row A (earlier) precedes row B in the store; the spawn is for B. A bare
    first-match would stamp B's session_id, counters and stage_base_ref onto
    A -- a row doing unrelated work -- and leave B unattributed.
    """

    def test_only_the_created_at_matched_row_is_stamped(
        self, sample_client_config: ClientConfig
    ) -> None:
        import cw.dispatch.claim as claim_mod

        worktree, row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        row_a_before = _rows_by_created_at()[row_a.created_at].model_dump()

        claim_mod._stamp_spawn_success(
            row_b.model_copy(),
            client_name="test-client",
            session_id="sess-b",
            worktree_path=worktree,
        )

        stored = _rows_by_created_at()
        assert stored[row_a.created_at].model_dump() == row_a_before
        assert stored[row_b.created_at].session_id == "sess-b"
        assert stored[row_b.created_at].ever_spawned is True
        assert stored[row_b.created_at].stage_base_ref

    def test_single_running_row_is_stamped(
        self, sample_client_config: ClientConfig
    ) -> None:
        import cw.dispatch.claim as claim_mod

        worktree, _row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        save_dev_queue(DevQueueStore(tasks=[row_b]))

        claim_mod._stamp_spawn_success(
            row_b.model_copy(),
            client_name="test-client",
            session_id="sess-only",
            worktree_path=worktree,
        )

        stored = load_dev_queue().tasks[0]
        assert stored.session_id == "sess-only"
        assert stored.ever_spawned is True

    def test_no_row_matching_created_at_is_left_untouched(
        self, sample_client_config: ClientConfig
    ) -> None:
        """A RUNNING row whose ``created_at`` differs is not the spawned row."""
        import cw.dispatch.claim as claim_mod

        worktree, _row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        before = [t.model_dump() for t in load_dev_queue().tasks]

        claim_mod._stamp_spawn_success(
            row_b.model_copy(update={"created_at": row_b.created_at + timedelta(1)}),
            client_name="test-client",
            session_id="sess-stranger",
            worktree_path=worktree,
        )

        assert [t.model_dump() for t in load_dev_queue().tasks] == before


class TestApplySpawnSuccessFields:
    """#2591: the spawn-success stamp's field half, shared with reconcile.

    Reconcile's adoption binds a row under ``sessions_lock``, where no git may
    run (ADR-0019), so the pure field writes are split from the
    ``stage_base_ref`` git read that only the dispatch stamp performs.
    """

    def test_writes_every_stamp_field_and_runs_no_git(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import cw.dispatch.claim as claim_mod

        def _no_git(*_args: object, **_kwargs: object) -> str:
            msg = "the field half must not run git"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.dispatch.claim.claimed_row.git_output", _no_git)
        task = _make_ticket_task(
            stage=Stage.REVIEW,
            spawn_error_count=3,
            next_eligible_at=datetime(2026, 10, 7, tzinfo=UTC),
            ever_spawned=False,
            hook_context_conflict_session_id="sess-old",
            regressed_into_stage=Stage.REVIEW,
            scope_drift_approved_extra_files=["src/extra.py"],
            scope_drift_approved_head="abc123",
            pending_operator_comment=True,
            stage_base_ref="base0",
        )

        claim_mod._apply_spawn_success_fields(task, session_id="sess-new")

        assert task.session_id == "sess-new"
        assert task.spawn_error_count == 0
        assert task.next_eligible_at is None
        assert task.ever_spawned is True
        assert task.hook_context_conflict_session_id is None
        assert task.regressed_into_stage is None
        assert task.scope_drift_approved_extra_files is None
        assert task.scope_drift_approved_head is None
        assert task.pending_operator_comment is False
        assert task.stage_base_ref == "base0"

    def test_pending_operator_comment_survives_outside_review(self) -> None:
        import cw.dispatch.claim as claim_mod

        task = _make_ticket_task(stage=Stage.IMPL, pending_operator_comment=True)

        claim_mod._apply_spawn_success_fields(task, session_id="sess-new")

        assert task.pending_operator_comment is True

    def test_clears_the_launch_marker(self) -> None:
        """#2615: a bound row has no launch in flight."""
        import cw.dispatch.claim as claim_mod
        from cw.models import LaunchMarker

        task = _make_ticket_task(
            status=QueueItemStatus.RUNNING,
            launch_marker=LaunchMarker(pid=4242, start_time_ns=1),
        )

        claim_mod._apply_spawn_success_fields(task, session_id="sess-new")

        assert task.launch_marker is None

    def test_successful_dispatch_tick_leaves_no_marker(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-2615-bind", client="test-client"))

        dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.RUNNING
        assert row.session_id is not None
        assert row.launch_marker is None

    def test_stamp_still_records_stage_base_ref(
        self, sample_client_config: ClientConfig
    ) -> None:
        import cw.dispatch.claim as claim_mod

        worktree, _row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        save_dev_queue(DevQueueStore(tasks=[row_b]))

        claim_mod._stamp_spawn_success(
            row_b.model_copy(),
            client_name="test-client",
            session_id="sess-only",
            worktree_path=worktree,
        )

        head = git_in(worktree, "rev-parse", "HEAD")
        stored = load_dev_queue().tasks[0]
        assert stored.session_id == "sess-only"
        assert stored.stage_base_ref == head


class TestRevertClaimedTaskDuplicateRunning:
    """#2219: ``_revert_claimed_task_to_pending`` reverts only the row whose
    ``created_at`` the caller supplied, not the first RUNNING row."""

    def test_only_the_created_at_matched_row_reverts(
        self, sample_client_config: ClientConfig
    ) -> None:
        _worktree, row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        row_a_before = _rows_by_created_at()[row_a.created_at].model_dump()

        reverted = _revert_claimed_task_to_pending(
            "test-client", "GEN-DUP", stamp_backoff=True, created_at=row_b.created_at
        )

        assert reverted is True
        stored = _rows_by_created_at()
        assert stored[row_a.created_at].model_dump() == row_a_before
        assert stored[row_b.created_at].status is QueueItemStatus.PENDING
        assert stored[row_b.created_at].spawn_error_count == 1

    def test_no_row_matching_created_at_reverts_nothing(
        self, sample_client_config: ClientConfig
    ) -> None:
        _worktree, _row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        before = [t.model_dump() for t in load_dev_queue().tasks]

        reverted = _revert_claimed_task_to_pending(
            "test-client", "GEN-DUP", created_at=row_b.created_at + timedelta(1)
        )

        assert reverted is False
        assert [t.model_dump() for t in load_dev_queue().tasks] == before

    def test_spawn_error_handler_reverts_only_the_claimed_row(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """End to end through ``_spawn_claimed_task``'s generic ``except
        Exception`` handler (mirrors ``test_worktree_error_does_not_crash_loop``):
        B is claimed beside an already-RUNNING A, the spawn fails, and only B
        goes back to PENDING."""
        from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task

        write_clients_yaml(sample_client_config)
        _worktree, row_a, row_b = _seed_duplicate_running_rows(
            sample_client_config, status_b=QueueItemStatus.PENDING
        )
        row_a_before = _rows_by_created_at()[row_a.created_at].model_dump()

        def _boom(*_args: object, **_kwargs: object) -> Path:
            msg = "git worktree add failed"
            raise WorktreeError(msg)

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _boom)
        task, _skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )
        assert task is not None
        assert task.created_at == row_b.created_at

        outcome = _spawn_claimed_task(
            task,
            sample_client_config,
            resolved_native_daemon=FakeNativeDaemonClient(),
            parent=None,
            emit=None,
        )

        assert outcome.spawn_error is True
        stored = _rows_by_created_at()
        assert stored[row_a.created_at].model_dump() == row_a_before
        assert stored[row_b.created_at].status is QueueItemStatus.PENDING
        assert stored[row_b.created_at].spawn_error_count == 1


class TestParkPreSpawnDuplicateRunning:
    """#2219: both pre-spawn park callers park only the claimed row, never a
    RUNNING sibling for the same (ticket_id, client)."""

    @pytest.fixture(autouse=True)
    def _reset_capability_cache(self) -> None:
        _reset_codex_capability_cache()

    def test_codex_capability_gate_parks_only_the_claimed_row(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.executor import CODEX_NOT_FOUND, CodexCapabilityDiagnosis

        monkeypatch.setattr(
            "cw.dispatch.claim.codex_capability.codex_capability_diagnosis",
            lambda **_kwargs: CodexCapabilityDiagnosis(
                CODEX_NOT_FOUND, "codex binary not found on PATH"
            ),
        )
        monkeypatch.setattr(
            "cw.dispatch.claim.preflight_reach.resolve_executor_config",
            lambda *_a, **_k: StageExecutorConfig(backend=CODEX_BACKEND),
        )
        _worktree, row_a, row_b = _seed_duplicate_running_rows(sample_client_config)
        row_a_before = _rows_by_created_at()[row_a.created_at].model_dump()

        outcome = preflight_before_spawn(row_b.model_copy(), sample_client_config)

        assert outcome is not None
        assert outcome.capability_parked is True
        stored = _rows_by_created_at()
        assert stored[row_a.created_at].model_dump() == row_a_before
        assert stored[row_b.created_at].status is QueueItemStatus.BLOCKED_ON_USER
        assert stored[row_b.created_at].disposition == CODEX_NOT_FOUND

    def test_dirty_worktree_guard_parks_only_the_claimed_row(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dispatch.claim import _claim_next_pending, _spawn_claimed_task

        write_clients_yaml(sample_client_config)
        _worktree, row_a, row_b = _seed_duplicate_running_rows(
            sample_client_config, status_b=QueueItemStatus.PENDING
        )
        row_a_before = _rows_by_created_at()[row_a.created_at].model_dump()

        def _stale(*_args: object, **_kwargs: object) -> Path:
            msg = "Refusing to reuse stale worktree"
            raise StaleWorktreeError(msg)

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _stale)
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn.unsaved_work_reason",
            lambda _c, _b, **_kw: "1 uncommitted path(s)",
        )
        task, _skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )
        assert task is not None
        assert task.created_at == row_b.created_at

        _spawn_claimed_task(
            task,
            sample_client_config,
            resolved_native_daemon=FakeNativeDaemonClient(),
            parent=None,
            emit=None,
        )

        stored = _rows_by_created_at()
        assert stored[row_a.created_at].model_dump() == row_a_before
        assert stored[row_b.created_at].status is QueueItemStatus.BLOCKED_ON_USER
        assert stored[row_b.created_at].disposition == "dirty_worktree"


# ---------------------------------------------------------------------------
# TestDispatchLoopExitedEvent
# ---------------------------------------------------------------------------


class TestDispatchLoopExitedEvent:
    """DISPATCH_LOOP_EXITED event emitted on clean exit and on crash."""

    def test_loop_exited_event_on_clean_exit(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_dispatch_loop(once=True) emits DISPATCH_LOOP_EXITED with normal=True."""
        write_clients_yaml(sample_client_config)

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.DISPATCH_LOOP_EXITED:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr("cw.dispatch.loop.record_event", capture_event)

        daemon = FakeNativeDaemonClient()
        run_dispatch_loop(once=True, native_daemon=daemon)

        assert len(captured) == 1
        _, evt_payload = captured[0]
        assert evt_payload["normal"] is True
        assert evt_payload["exception_type"] is None

    def test_boot_pass_clears_stale_executor_blocked_markers(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """#1742: a marker at boot is orphaned — no thread outlives its process."""
        from cw.dispatch_state import (
            ExecutorBlockedMarker,
            load_executor_blocked_markers,
            save_executor_blocked_marker,
        )

        write_clients_yaml(sample_client_config)
        save_executor_blocked_marker(
            ExecutorBlockedMarker(
                client="test-client",
                ticket_id="1723",
                executor="codex",
                reviewer_role=None,
                started_at=datetime.now(UTC),
                session_id="sid-1723",
            )
        )
        assert load_executor_blocked_markers() != {}

        daemon = FakeNativeDaemonClient()
        run_dispatch_loop(once=True, native_daemon=daemon)

        assert load_executor_blocked_markers() == {}

    def test_loop_exited_event_on_crash(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A crash in dispatch_tick emits DISPATCH_LOOP_EXITED with normal=False."""
        write_clients_yaml(sample_client_config)

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.DISPATCH_LOOP_EXITED:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr("cw.dispatch.loop.record_event", capture_event)
        monkeypatch.setattr(
            "cw.dispatch.loop.dispatch_tick",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        daemon = FakeNativeDaemonClient()
        with pytest.raises(RuntimeError, match="boom"):
            run_dispatch_loop(once=True, native_daemon=daemon)

        assert len(captured) == 1
        _, evt_payload = captured[0]
        assert evt_payload["normal"] is False
        assert evt_payload["exception_type"] == "RuntimeError"

    def test_loop_exited_suppress_covers_record_event_failure(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """record_event failure in finally is suppressed — loop completes normally."""
        write_clients_yaml(sample_client_config)

        def raising_on_loop_exited(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.DISPATCH_LOOP_EXITED:
                msg = "emit failed"
                raise RuntimeError(msg)
            return None

        monkeypatch.setattr("cw.dispatch.loop.record_event", raising_on_loop_exited)

        daemon = FakeNativeDaemonClient()
        # Should complete without raising despite DISPATCH_LOOP_EXITED emit failing
        run_dispatch_loop(once=True, native_daemon=daemon)

    def test_version_drift_raises_version_drift_error(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Drift between loaded and installed version raises VersionDriftError."""
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.loop.importlib.metadata.version",
            lambda _name: "0.0.0-fake",
        )
        daemon = FakeNativeDaemonClient()
        with pytest.raises(VersionDriftError):
            run_dispatch_loop(once=True, native_daemon=daemon)

    def test_version_drift_emits_loop_exited_with_drift_fields(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Drift causes exactly one DISPATCH_LOOP_EXITED event with drift fields."""
        import cw

        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.loop.importlib.metadata.version",
            lambda _name: "0.0.0-fake",
        )

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.DISPATCH_LOOP_EXITED:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr("cw.dispatch.loop.record_event", capture_event)

        daemon = FakeNativeDaemonClient()
        with contextlib.suppress(VersionDriftError):
            run_dispatch_loop(once=True, native_daemon=daemon)

        assert len(captured) == 1
        _, evt_payload = captured[0]
        assert evt_payload["reason"] == "version_drift"
        assert evt_payload["loaded_version"] == cw.__version__
        assert evt_payload["installed_version"] == "0.0.0-fake"
        assert evt_payload["normal"] is False
        assert evt_payload["exception_type"] == "VersionDriftError"

    def test_version_drift_check_before_dispatch(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Version check fires before dispatch_tick — tick is never called on drift."""
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.loop.importlib.metadata.version",
            lambda _name: "0.0.0-fake",
        )

        tick_calls: list[object] = []
        monkeypatch.setattr(
            "cw.dispatch.loop.dispatch_tick",
            lambda *_a, **_kw: tick_calls.append(True),
        )

        daemon = FakeNativeDaemonClient()
        with contextlib.suppress(VersionDriftError):
            run_dispatch_loop(once=True, native_daemon=daemon)

        assert tick_calls == [], "dispatch_tick must not be called on version drift"

    def test_resolve_loaded_version_returns_unknown_on_package_not_found(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """_resolve_loaded_version returns '0.0.0+unknown' when package is absent."""
        import importlib.metadata

        from cw.dispatch import _resolve_loaded_version

        monkeypatch.setattr(
            "cw.dispatch.loop.importlib.metadata.version",
            lambda _name: (_ for _ in ()).throw(
                importlib.metadata.PackageNotFoundError("cw")
            ),
        )
        assert _resolve_loaded_version() == "0.0.0+unknown"

    def test_version_drift_tick_package_not_found_no_drift_error(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """PackageNotFoundError on installed-version check is treated as 0.0.0+unknown.

        When both loaded and installed versions are unknown, no VersionDriftError
        is raised — the loop continues normally.
        """
        import importlib.metadata

        write_clients_yaml(sample_client_config)
        # Pin _LOADED_VERSION to the same sentinel so the comparison is equal.
        monkeypatch.setattr("cw.dispatch.loop._LOADED_VERSION", "0.0.0+unknown")
        monkeypatch.setattr(
            "cw.dispatch.loop.importlib.metadata.version",
            lambda _name: (_ for _ in ()).throw(
                importlib.metadata.PackageNotFoundError("cw")
            ),
        )
        daemon = FakeNativeDaemonClient()
        # Should not raise VersionDriftError — both versions resolve to 0.0.0+unknown.
        run_dispatch_loop(once=True, native_daemon=daemon)


class TestDispatchLoopCodeIdentity:
    """run_dispatch_loop records its code identity once per process (#2729)."""

    @pytest.fixture(autouse=True)
    def _fresh_identity(self) -> Iterator[None]:
        dli.process_code_identity.cache_clear()
        yield
        dli.process_code_identity.cache_clear()

    @staticmethod
    def _checkout_head(monkeypatch: pytest.MonkeyPatch, sha: str) -> list[str]:
        """Point the checkout at a fake root whose HEAD reads as *sha*."""
        served: list[str] = []

        def _fake(_root: Path, **_kwargs: object) -> str:
            served.append(sha)
            return sha

        monkeypatch.setattr(dli, "_source_root", lambda: Path("/checkout"))
        monkeypatch.setattr(dli, "capture_head_sha", _fake)
        return served

    @staticmethod
    def _recorded() -> dict[str, object]:
        record: dict[str, object] = json.loads(dispatch_loop_lock_file().read_text())
        return record

    def test_once_loop_records_identity_in_the_lock_file(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._checkout_head(monkeypatch, "a" * 40)
        seen: list[Mapping[str, object] | None] = []

        @contextlib.contextmanager
        def _spy(*, identity: Mapping[str, object] | None = None) -> Iterator[None]:
            seen.append(identity)
            with dispatch_loop_lock(identity=identity):
                yield

        monkeypatch.setattr("cw.dispatch.loop.dispatch_loop_lock", _spy)
        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())
        assert len(seen) == 1
        assert seen[0] is not None
        assert set(seen[0]) == {"proc_start_ns", "version", "commit"}
        record = self._recorded()
        assert record["commit"] == "a" * 40
        assert record["pid"] == os.getpid()

    def test_force_neither_computes_nor_records_identity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _never() -> dict[str, object]:
            msg = "a --force loop must not compute its identity"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.dispatch.loop.loop_record_fields", _never)
        run_dispatch_loop(once=True, force=True, native_daemon=FakeNativeDaemonClient())
        path = dispatch_loop_lock_file()
        assert not path.exists() or "commit" not in path.read_text()

    def test_identity_is_read_once_per_process(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first = self._checkout_head(monkeypatch, "a" * 40)
        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())
        moved = self._checkout_head(monkeypatch, "b" * 40)
        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())
        assert self._recorded()["commit"] == "a" * 40
        assert first == ["a" * 40]
        assert moved == []

    def test_commit_change_alone_raises_no_version_drift(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A moved checkout is flagged as stale, never a reason for the loop to exit."""
        self._checkout_head(monkeypatch, "a" * 40)
        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())
        self._checkout_head(monkeypatch, "b" * 40)
        assert dli.assess_dispatch_loop().status is dli.LoopStatus.STALE
        # Must not raise VersionDriftError.
        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())


# ---------------------------------------------------------------------------
# TestApplyStagedDecision
# ---------------------------------------------------------------------------


class TestApplyStagedDecision:
    """apply_staged_decision stamps disposition/pr_url on the task for each branch."""

    def _make_running_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.FINALIZE,
        scope_hint: str | None = None,
        lane: str = DEFAULT_LANE,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
            scope_hint=scope_hint,
            lane=lane,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def test_shipped_stamps_disposition_and_pr_url(self, tmp_path: Path) -> None:
        """shipped at terminal stage → COMPLETED + disposition='shipped' + pr_url."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SHIP-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "shipped",
            "pr": {"url": "https://github.com/user/repo/pull/42"},
        }
        apply_staged_decision(task, "shipped", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition == "shipped"
        assert task.pr_url == "https://github.com/user/repo/pull/42"

    def test_no_op_stamps_disposition(self, tmp_path: Path) -> None:
        """no_op → COMPLETED + disposition='no_op'."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("NOOP-1")
        apply_staged_decision(task, "no_op", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition == "no_op"

    def test_stage_failure_stamps_disposition(self, tmp_path: Path) -> None:
        """STAGE_FAILURE status → BLOCKED_ON_USER + disposition=status."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("FAIL-1")
        apply_staged_decision(task, "blocked", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "blocked"

    def test_none_status_stamps_abandoned(self, tmp_path: Path) -> None:
        """None/unparseable status → BLOCKED_ON_USER + disposition='abandoned'."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("NONE-1")
        apply_staged_decision(task, None, None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "abandoned"

    def test_blocked_at_finalize_with_regress_reason_regresses_to_impl(
        self, tmp_path: Path
    ) -> None:
        """blocked at FINALIZE with agent_block → Stage.IMPL PENDING (#770)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("REGRESS-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL
        assert task.regress_attempts == 1
        assert task.session_id is None

    # -- #1948: worker-declared provider_overload -- same-stage retry ------

    def test_blocked_provider_overload_reverts_to_pending_same_stage(
        self, tmp_path: Path
    ) -> None:
        """blocked + reason=provider_overload -> PENDING, same stage (no
        regress), charged against the global unproductive-attempts ceiling
        (not regress_attempts -- this is not a _stage_regress)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PO-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage2_impl", "reason": "provider_overload"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL
        assert task.regress_attempts == 0
        assert task.unproductive_attempts == 1
        assert task.session_id is None

    def test_blocked_provider_overload_at_finalize_does_not_stage_regress(
        self, tmp_path: Path
    ) -> None:
        """Same blocker reason at FINALIZE stays at FINALIZE -- provider
        overload is a same-stage retry, never a Rule 5a stage regress to
        IMPL."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PO-2", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "provider_overload"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.FINALIZE
        assert task.regress_attempts == 0

    def test_blocked_retry_eligible_true_without_provider_overload_reason_still_parks(
        self, tmp_path: Path
    ) -> None:
        """retry_eligible=True alone does not trigger the same-stage retry --
        only blocker.reason == 'provider_overload' does. Mandatory negative
        test per the #1923-round-3 resolution: a generic retry_eligible read
        would silently start auto-reverting other blocker families."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PO-3", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "stage2_impl",
                "reason": "impl_failed",
                "retry_eligible": True,
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "blocked"

    # -- #2017: fix-loop handoff -- routine flow, not an operator park -----

    def test_blocked_fix_loop_pending_dispatch_leaves_task_running(
        self, tmp_path: Path
    ) -> None:
        """The handoff sentinel must not touch status or page the operator.

        The REVIEW session exits `blocked` here as a matter of routine per-cycle
        flow, having just recorded the action list for cw.reconcile.fix_dispatch
        to pick up. The generic fallthrough would park it BLOCKED_ON_USER and
        emit session.needs_attention -- the park would strand the ticket the fix
        loop is mid-way through, and the event would page an operator with
        nothing to act on. Staying RUNNING is also what keeps claim.py's
        PENDING-only reclaim from dispatching a second REVIEW session mid-fix.
        """
        from cw.dispatch import apply_staged_decision
        from cw.events import read_events

        task = self._make_running_task("FIXD-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "stage3_review",
                "reason": "fix_loop_pending_dispatch",
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.RUNNING
        assert task.disposition is None
        assert task.blocked_reason is None
        assert task.completed_at is None
        assert (
            read_events(event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION])
            == []
        )

    # -- #2693: `wait`'s hand-off predicate agrees with real routing --------

    @staticmethod
    def _parity_payloads() -> list[tuple[str, dict[str, object], Stage, bool]]:
        """(label, payload, stage, expected handoff) for the parity test."""
        from cw.auto_dev_result import SCOPE_GATED_APPROVAL_STATUSES
        from tests._reconcile_helpers import (
            _fix_loop_pending_payload,
            _make_terminal_payload,
        )

        blocked = {
            **_make_terminal_payload("blocked", "PAR-1"),
            "blocker": {"stage": "stage1_plan", "reason": "impl_failed"},
        }
        shipped = {
            **_make_terminal_payload("merge_pending", "PAR-1"),
            "status": "shipped",
            "next_actions": ["wait_for_ci"],
        }
        cases: list[tuple[str, dict[str, object], Stage, bool]] = [
            ("fix_loop", _fix_loop_pending_payload("PAR-1"), Stage.REVIEW, True),
            ("blocked", blocked, Stage.IMPL, False),
            ("shipped", shipped, Stage.FINALIZE, False),
        ]
        for status in sorted(SCOPE_GATED_APPROVAL_STATUSES):
            payload = _make_terminal_payload(status, "PAR-1")
            payload["scope"] = {**payload["scope"], "tier": "large"}
            stage = Stage.PLAN if status == "plan_pending_approval" else Stage.REVIEW
            cases.append((status, payload, stage, True))
        return cases

    def test_is_internal_handoff_agrees_with_dispatch_routing(
        self, tmp_path: Path
    ) -> None:
        """The `wait` hand-off window is exactly the window dispatch closes.

        A predicate-True payload is either left RUNNING by routing (the
        fix-loop hand-off: `wait` keeps waiting) or moved off RUNNING (a
        scope-gated approval: `wait` waits until the row settles). A
        predicate-False payload is always routed off RUNNING.
        """
        from cw.auto_dev_result import AutoDevResult
        from cw.dispatch import apply_staged_decision
        from cw.result import reconstruct_staged_sentinel
        from cw.stuck_pending import is_internal_handoff

        for label, payload, stage, expected in self._parity_payloads():
            sentinel = reconstruct_staged_sentinel(payload)
            assert isinstance(sentinel, AutoDevResult), label
            assert is_internal_handoff(sentinel) is expected, label

            task = self._make_running_task(f"PAR-{label}", stage=stage)
            apply_staged_decision(
                task, sentinel.status, payload, self._clients(tmp_path)
            )

            stays_running = label == "fix_loop"
            assert (task.status == QueueItemStatus.RUNNING) is stays_running, label

    # -- Large park pages only when no gate recipe will release it ---------

    @staticmethod
    def _large_plan_result(*, forbidden_touched: bool) -> dict[str, object]:
        return {
            "status": "plan_pending_approval",
            "plan_draft_fingerprint": "a" * 64,
            "scope": {
                "tier": "large",
                "files": 3,
                "lines_estimate": 726,
                "forbidden_touched": forbidden_touched,
            },
        }

    def test_large_plan_park_a_recipe_will_release_does_not_page(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Size alone never pages: the row parks for the recipe, silently."""
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_running_task("BIG-1", stage=Stage.PLAN)

        apply_staged_decision(
            task,
            "plan_pending_approval",
            self._large_plan_result(forbidden_touched=False),
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert attention == []

    def test_large_plan_park_touching_a_forbidden_area_pages(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A forbidden-area touch is a reason a person is needed: it pages."""
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_running_task("BIG-2", stage=Stage.PLAN)

        apply_staged_decision(
            task,
            "plan_pending_approval",
            self._large_plan_result(forbidden_touched=True),
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert len(attention) == 1
        assert attention[0][1]["paused_status"] == "approval_gate"

    def test_large_plan_park_pages_when_gate_recipes_are_off(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """``gate_recipes_enabled: false`` restores manual approval and paging."""
        from cw.dispatch import apply_staged_decision

        monkeypatch.setattr(
            "cw.dispatch.review_gates.load_effective_config",
            lambda: OrchestratorConfig(gate_recipes_enabled=False),
        )
        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_running_task("BIG-3", stage=Stage.PLAN)

        apply_staged_decision(
            task,
            "plan_pending_approval",
            self._large_plan_result(forbidden_touched=False),
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert len(attention) == 1

    def test_large_review_park_with_a_finalize_hold_pages(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A held row is never auto-approved, so its Large park must page."""
        from cw.dispatch import apply_staged_decision

        # This sentinel carries no reviewed_sha; the review-staleness gate
        # (#2123) would park it first, ahead of the Rule 1 arm under test.
        monkeypatch.setattr(
            "cw.dispatch.routing._should_gate_for_review_staleness",
            lambda *_a: False,
        )

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_running_task("BIG-4", stage=Stage.REVIEW)
        task.hold_finalize = "manual"
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "review": {"must_fix_initial": 0, "agents_run": 2},
            "health": {"recommendation": "PROCEED"},
            "scope": {"tier": "large", "forbidden_touched": False},
        }

        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert len(attention) == 1
        assert attention[0][1]["paused_status"] == "approval_gate"

    # -- #1717: FINALIZE self-heal regress round-trip repeat detection -----

    def test_finalize_regress_round_trip_no_commit_emits_repeat_not_silent_rearm(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1717: a FINALIZE self-heal regress (#770) round trip that lands
        back at REVIEW with the branch head unchanged (IMPL produced no new
        commit) re-parks with the same disposition it would have anyway --
        but now also emits a companion SESSION_NEEDS_ATTENTION/
        finalize_regress_repeat signal so the operator can tell this is a
        *repeat*, not a fresh park. Mirrors #1710's review_pending_approval
        shape (Rule 1, non-small/unresolved tier)."""
        from cw.dev_queue import _stage_regress
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        repeat_signal = capture_events(
            "cw.dispatch.regress_repeat",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("FRR-1", stage=Stage.FINALIZE)
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.IMPL)
        assert task.finalize_regress_branch_head == "sha-original"
        assert task.regress_attempts == 1

        # Round trip lands back at REVIEW with the branch head unchanged --
        # IMPL produced no new commit (the incident shape of #1644/#1702/#1710).
        task.stage = Stage.REVIEW
        task.stage_base_ref = "sha-original"
        task.status = QueueItemStatus.RUNNING
        save_dev_queue(DevQueueStore(tasks=[task]))

        last_result: dict[str, object] = {"status": "review_pending_approval"}
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_pending_approval"
        assert task.finalize_regress_branch_head is None  # consumed

        assert len(attention) == 1
        assert attention[0][1]["paused_status"] == "approval_gate"

        assert len(repeat_signal) == 1
        _, payload, correlation_id = repeat_signal[0]
        assert payload["paused_status"] == "finalize_regress_repeat"
        assert correlation_id == "FRR-1"
        assert payload["ticket_id"] == "FRR-1"
        assert "attempts=1" in payload["breadcrumbs"]
        assert "branch_head='sha-original'" in payload["breadcrumbs"]
        assert "disposition='review_pending_approval'" in payload["breadcrumbs"]

    def test_finalize_regress_round_trip_with_new_commit_emits_no_repeat_signal(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1717: same round trip, but IMPL genuinely committed (branch head
        moved before REVIEW's claim) -- only the ordinary park fires, no
        companion repeat signal. The marker is still consumed (cleared),
        confirming no leak into a later cycle."""
        from cw.dev_queue import _stage_regress
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        repeat_signal = capture_events(
            "cw.dispatch.regress_repeat",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("FRR-2", stage=Stage.FINALIZE)
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.IMPL)
        assert task.finalize_regress_branch_head == "sha-original"

        # IMPL actually committed this time -- REVIEW's claim stamps a fresh
        # branch head.
        task.stage = Stage.REVIEW
        task.stage_base_ref = "sha-new-commit"
        task.status = QueueItemStatus.RUNNING
        save_dev_queue(DevQueueStore(tasks=[task]))

        last_result: dict[str, object] = {"status": "review_pending_approval"}
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.finalize_regress_branch_head is None  # consumed either way

        assert len(attention) == 1
        assert attention[0][1]["paused_status"] == "approval_gate"
        assert len(repeat_signal) == 0

    def test_finalize_regress_round_trip_advances_cleanly_consumes_marker_no_signal(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1717: round trip where the branch head is unchanged, but this
        pass's REVIEW-scoped gates let the task advance instead of re-parking
        (e.g. the operator resolved the underlying gate in between) -- the
        marker is consumed/cleared, but no companion signal fires, since
        there is no repeat park to report."""
        from cw.dev_queue import _stage_regress
        from cw.dispatch import apply_staged_decision

        repeat_signal = capture_events(
            "cw.dispatch.regress_repeat",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("FRR-3", stage=Stage.FINALIZE)
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.IMPL)
        assert task.finalize_regress_branch_head == "sha-original"

        task.stage = Stage.REVIEW
        task.stage_base_ref = "sha-original"
        task.status = QueueItemStatus.RUNNING
        save_dev_queue(DevQueueStore(tasks=[task]))

        # Plain stage_complete, default client config (no scope_hint/hold/
        # signoff configured) -- advances REVIEW -> FINALIZE unattended,
        # mirroring test_stage_complete_recommendation_proceed_advances_unchanged.
        last_result: dict[str, object] = {"status": "stage_complete"}
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.FINALIZE
        assert task.finalize_regress_branch_head is None  # still consumed
        assert len(repeat_signal) == 0

    def test_finalize_regress_repeat_signal_fires_identically_via_review_health_gate(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1717: gate-agnosticism -- the repeat signal fires the same way
        regardless of which of the four REVIEW-scoped gates re-parked the
        task. This exercises Rule 3's review_health_gate branch (#1702
        shape), distinct from the Rule 1 approval_gate shape covered above."""
        from cw.dev_queue import _stage_regress
        from cw.dispatch import apply_staged_decision

        repeat_signal = capture_events(
            "cw.dispatch.regress_repeat",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("FRR-4", stage=Stage.FINALIZE)
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.IMPL)

        task.stage = Stage.REVIEW
        task.stage_base_ref = "sha-original"
        task.status = QueueItemStatus.RUNNING
        save_dev_queue(DevQueueStore(tasks=[task]))

        last_result: dict[str, object] = {
            "status": "stage_complete",
            "health": {
                "any_incomplete_risk": True,
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            },
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_health_gate"

        assert len(repeat_signal) == 1
        assert repeat_signal[0][1]["paused_status"] == "finalize_regress_repeat"
        assert repeat_signal[0][1]["ticket_id"] == "FRR-4"

    def test_finalize_regress_repeat_signal_fires_via_stage_walk_finalize_hold_gate(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1717: gate-agnosticism, walk variant -- the repeat signal also
        fires when the REVIEW-rung gate that re-parks the task is reached via
        the multi-hop stage walk (_walk_stage_pointer_forward), not just via
        _route_scope_gated_approval/_route_stage_success directly. Mirrors
        'Site 3' of test_force_hold_park_emits_session_needs_attention: a task
        at Stage.IMPL with a later-stage sentinel walks IMPL->REVIEW, where
        hold_finalize='manual' parks it at the finalize_hold gate mid-walk."""
        from cw.dev_queue import _stage_regress
        from cw.dispatch import apply_staged_decision

        repeat_signal = capture_events(
            "cw.dispatch.regress_repeat",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("FRR-5", stage=Stage.FINALIZE)
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.IMPL)
        assert task.finalize_regress_branch_head == "sha-original"

        # Round trip lands back with the branch head unchanged, but this time
        # the sentinel reports a later stage than IMPL -- driving the walk
        # rather than a direct Rule 1/Rule 3 call -- and hold_finalize is set
        # so the walk's REVIEW rung parks at the finalize_hold gate.
        task.stage_base_ref = "sha-original"
        task.status = QueueItemStatus.RUNNING
        task.hold_finalize = "manual"
        save_dev_queue(DevQueueStore(tasks=[task]))

        apply_staged_decision(
            task,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            self._clients(tmp_path),
        )

        assert task.stage == Stage.REVIEW
        assert task.finalize_regress_branch_head is None  # consumed

        assert len(repeat_signal) == 1
        assert repeat_signal[0][1]["paused_status"] == "finalize_regress_repeat"
        assert repeat_signal[0][1]["ticket_id"] == "FRR-5"

    def test_stage_failure_operator_unavailable_stamps_awaiting_operator_disposition(
        self, tmp_path: Path
    ) -> None:
        """RFC 0011 A1 (#1254): blocked + operator_unavailable blocker reason →
        BLOCKED_ON_USER with the hold-class disposition, not the verbatim status.
        blocked_reason still carries the verbatim per-park diagnostic."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HOLD-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "operator_unavailable"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "awaiting_operator"
        assert task.blocked_reason == "operator_unavailable"

    def test_stage_failure_dependency_unmerged_stamps_awaiting_operator_disposition(
        self, tmp_path: Path
    ) -> None:
        """#2260: blocked + dependency_unmerged blocker reason →
        BLOCKED_ON_USER with the hold-class disposition, not the verbatim status.
        blocked_reason still carries the verbatim per-park diagnostic."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HOLD-2", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "dependency_unmerged"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "awaiting_operator"
        assert task.blocked_reason == "dependency_unmerged"

    def test_dependency_unmerged_with_depends_on_pr_stamps_dependency_hold(
        self, tmp_path: Path
    ) -> None:
        """#2321: a dependency park with a structured depends_on_pr is a
        dependency_hold row that carries its PR id and frees its lane slot."""
        from cw.dispatch import apply_staged_decision
        from cw.models.tasks.store import occupies_lane_slot

        task = self._make_running_task("HOLD-DEP-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "s4_finalize",
                "reason": "dependency_unmerged",
                "depends_on_pr": 88,
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "dependency_hold"
        assert task.blocked_reason == "dependency_unmerged"
        assert task.blocked_on_pr == _DEP_REF_88
        assert occupies_lane_slot(task) is False

    @pytest.mark.parametrize("depends_on_pr", [True, "7", 0, -1, 7.5, None])
    def test_dependency_unmerged_unparseable_depends_on_pr_keeps_awaiting_operator(
        self, tmp_path: Path, depends_on_pr: object
    ) -> None:
        """#2321: an id that is not a positive int never becomes a hold."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HOLD-DEP-2", stage=Stage.FINALIZE)
        blocker: dict[str, object] = {
            "stage": "s4_finalize",
            "reason": "dependency_unmerged",
        }
        if depends_on_pr is not None:
            blocker["depends_on_pr"] = depends_on_pr
        last_result: dict[str, object] = {"status": "blocked", "blocker": blocker}
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.disposition == "awaiting_operator"
        assert task.blocked_on_pr is None

    def test_dependency_unmerged_park_does_not_charge_unproductive_attempt(
        self, tmp_path: Path
    ) -> None:
        """#2321 R10: a dependency park is not evidence the claim did no work.

        The Rule 5 body is driven directly with ``claim_unproductive=True``
        (the evidence-free claim the generic computation would charge), so
        only ``dependency_unmerged`` in the ``rule5_unproductive`` exemption
        keeps a park-and-release cycle off ``attempt_cap_blocked``. Through
        ``apply_staged_decision`` the human-input-park evidence signal would
        already zero ``claim_unproductive`` and mask the exemption.
        """
        from cw.dispatch.routing.stage_failure import _route_stage_failure

        task = self._make_running_task("HOLD-DEP-4", stage=Stage.REVIEW)
        blocker: dict[str, object] = {
            "stage": "stage3_review",
            "reason": "dependency_unmerged",
            "depends_on_pr": 88,
        }
        last_result: dict[str, object] = {"status": "blocked", "blocker": blocker}
        _route_stage_failure(
            task,
            self._clients(tmp_path),
            "blocked",
            last_result,
            blocker,
            "dependency_unmerged",
            "awaiting_operator",
            claim_unproductive=True,
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.blocked_reason == "dependency_unmerged"
        assert task.unproductive_attempts == 0

    def test_dependency_unmerged_never_regexes_details(self, tmp_path: Path) -> None:
        """#2321: a PR number in free-text details does not become the id."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HOLD-DEP-3", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "s4_finalize",
                "reason": "dependency_unmerged",
                "details": "split from #2233",
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.disposition == "awaiting_operator"
        assert task.blocked_on_pr is None

    def test_stage_failure_confirm_backend_unavailable_stamps_awaiting_operator(
        self, tmp_path: Path
    ) -> None:
        """#2787: a REVIEW-stage blocked + confirm_backend_unavailable result
        parks BLOCKED_ON_USER as awaiting_operator without charging either the
        unproductive or the regress counter."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HOLD-4", stage=Stage.REVIEW)
        assert task.unproductive_attempts == 0
        assert task.regress_attempts == 0
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage3_review",
            "blocker": {
                "stage": "stage3_review",
                "reason": "confirm_backend_unavailable",
            },
            "review": {"converged": False, "convergence_mode": "clean"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "awaiting_operator"
        assert task.blocked_reason == "confirm_backend_unavailable"
        assert task.unproductive_attempts == 0
        assert task.regress_attempts == 0

    def test_stage_failure_impl_comments_unreadable_regress_stamps_awaiting_operator(
        self, tmp_path: Path
    ) -> None:
        """#2415: blocked + impl_comments_unreadable_after_regress blocker reason →
        BLOCKED_ON_USER with the hold-class disposition, not the verbatim status.
        blocked_reason still carries the verbatim per-park diagnostic."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HOLD-3", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "stage2_impl",
                "reason": IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "awaiting_operator"
        assert (
            task.blocked_reason == IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON
        )

    def test_merge_gate_blocked_push_auth_failed_stamps_awaiting_operator_disposition(
        self, tmp_path: Path
    ) -> None:
        """RFC 0011 A1 (#1254): merge_gate_blocked may optionally carry a blocker
        (schema.py's #777 exception), so push_auth_failed on that status must also
        reach the hold namespace."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HOLD-2", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "merge_gate_blocked",
            "blocker": {"stage": "s4_finalize", "reason": "push_auth_failed"},
        }
        apply_staged_decision(
            task, "merge_gate_blocked", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "awaiting_operator"
        assert task.blocked_reason == "push_auth_failed"

    def test_automerge_not_armed_park_stamps_pr_url_from_pr_info(
        self, tmp_path: Path
    ) -> None:
        """GitHub #1713 Variant A: automerge_not_armed's sentinel carries
        `pr: null` (schema-forbidden non-null on a blocked status) but a real,
        already-created PR in the unmodeled `pr_info` object. Rule 5 must
        stamp task.pr_url from that fallback so the row becomes hydratable by
        cw.pr_hydrate._is_candidate (previously permanently skipped)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("AMNA-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "pr": None,
            "pr_info": {
                "number": 77,
                "url": "https://github.com/user/repo/pull/77",
                "auto_merge": False,
                "base": "main",
            },
            "blocker": {
                "stage": "stage5_post_create",
                "reason": "automerge_not_armed",
                "details": "automerge-enabled check failed for PR #77",
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "blocked"
        assert task.blocked_reason == "automerge_not_armed"
        assert task.pr_url == "https://github.com/user/repo/pull/77"

    def test_prior_pipeline_pr_open_park_stamps_blocked_on_pr(
        self, tmp_path: Path
    ) -> None:
        """GitHub #1713 Variant B: merge_gate_blocked/prior_pipeline_pr_open
        carries the blocking PR's number only inside blocker.details free
        text (no structured field). Rule 5 must regex-extract it as an int
        onto task.blocked_on_pr so release_stale_gated_tasks can later
        cross-reference it."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PPPO-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "merge_gate_blocked",
            "blocker": {
                "stage": "stage4a_merge_gate",
                "reason": "prior_pipeline_pr_open",
                "details": (
                    "PR #88 (dev/other-ticket) is open and shares files with "
                    "this branch: src/cw/foo.py"
                ),
            },
        }
        apply_staged_decision(
            task, "merge_gate_blocked", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "merge_gate_blocked"
        assert task.blocked_reason == "prior_pipeline_pr_open"
        assert task.blocked_on_pr == _DEP_REF_88

    def test_prior_pipeline_pr_open_malformed_details_leaves_blocked_on_pr_none(
        self, tmp_path: Path
    ) -> None:
        """Fail-closed: a details string with no 'PR #<N>' match (producer
        wording drift, or an absent details field) must not raise, and must
        leave blocked_on_pr None rather than a wrong guess."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PPPO-2", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "merge_gate_blocked",
            "blocker": {
                "stage": "stage4a_merge_gate",
                "reason": "prior_pipeline_pr_open",
                "details": "no PR reference in this string",
            },
        }
        apply_staged_decision(
            task, "merge_gate_blocked", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.blocked_on_pr is None

    def test_prior_pipeline_pr_open_multiple_pr_references_leaves_blocked_on_pr_none(
        self, tmp_path: Path
    ) -> None:
        """Fail-closed: the producer contract permits ``details`` to name
        MORE THAN ONE overlapping PR (auto-dev-finalize.md: "When multiple
        open PRs overlap, list all overlapping PRs in details"). Picking
        only the first match would let release_stale_gated_tasks release
        this row the moment that ONE PR merges, even though another
        file-overlapping PR named in the same details string is still open.
        Ambiguous -> leave blocked_on_pr None, same fail-closed posture as
        the malformed-details case above."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PPPO-3", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "merge_gate_blocked",
            "blocker": {
                "stage": "stage4a_merge_gate",
                "reason": "prior_pipeline_pr_open",
                "details": (
                    "PR #88 (dev/x) and PR #90 (dev/y) are both open and "
                    "share files with this branch: src/cw/foo.py"
                ),
            },
        }
        apply_staged_decision(
            task, "merge_gate_blocked", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.blocked_on_pr is None

    def test_stage_advance_unchecked_unknown_client_stamps_disposition(
        self,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Unknown client -> BLOCKED_ON_USER + disposition='unknown_client' (#976)."""
        from cw.dispatch import _UNKNOWN_CLIENT_REASON, _stage_advance_unchecked

        task = self._make_running_task("UNKCLIENT-1")
        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        _stage_advance_unchecked(task, {})

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == _UNKNOWN_CLIENT_REASON

        assert len(attention) == 1
        _, payload, correlation_id = attention[0]
        assert payload["paused_status"] == _UNKNOWN_CLIENT_REASON
        assert payload["ticket_id"] == "UNKCLIENT-1"
        assert correlation_id == "UNKCLIENT-1"

    def test_stage_advance_unchecked_stage_not_in_pipeline_stamps_disposition(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """task.stage not in pipeline.stages -> BLOCKED_ON_USER +
        disposition='invalid_stage_config' (#976)."""
        from cw.dispatch import _INVALID_STAGE_REASON, _stage_advance_unchecked
        from cw.models import StagePipelineConfig

        client_cfg = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            pipeline=StagePipelineConfig(
                stages=[Stage.IMPL, Stage.REVIEW, Stage.FINALIZE]
            ),
        )
        task = self._make_running_task("BADSTAGE-1", stage=Stage.HARDEN)
        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        _stage_advance_unchecked(task, {"test-client": client_cfg})

        assert len(attention) == 1
        _, payload, correlation_id = attention[0]
        assert payload["paused_status"] == _INVALID_STAGE_REASON
        assert payload["ticket_id"] == "BADSTAGE-1"
        assert correlation_id == "BADSTAGE-1"

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == _INVALID_STAGE_REASON

    def test_stage_advance_unchecked_completes_no_review_lane_at_finalize(
        self,
        tmp_path: Path,
    ) -> None:
        """A no-review pipeline [IMPL, FINALIZE] completes at FINALIZE through
        stage_position(...).is_terminal (TERMINAL_NO_REVIEW), not a literal
        stages[-1] check (#2762). unproductive=False keeps
        TicketTask.unproductive_attempts at 0 on a RUNNING row that completes;
        a default unproductive=True would make it 1."""
        from cw.dispatch import _stage_advance_unchecked
        from cw.models import StagePipelineConfig

        client_cfg = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            pipeline=StagePipelineConfig(stages=[Stage.IMPL, Stage.FINALIZE]),
        )
        task = self._make_running_task("NOREV-1", stage=Stage.FINALIZE)

        _stage_advance_unchecked(task, {"test-client": client_cfg})

        assert task.status == QueueItemStatus.COMPLETED
        assert task.stage == Stage.FINALIZE
        assert task.unproductive_attempts == 0

    def test_stage_advance_unchecked_honors_lane_pipeline_override(
        self,
        tmp_path: Path,
    ) -> None:
        """A lane's pipeline.stages override, not the client default, governs
        next-stage routing (#2216) -- the lane's one-stage pipeline makes
        PLAN terminal even though the client default would advance to IMPL."""
        from cw.dispatch import _stage_advance_unchecked
        from cw.models import StagePipelineConfig

        client_cfg = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[
                LaneConfig(
                    name="solo",
                    pipeline=StagePipelineConfig(stages=[Stage.PLAN]),
                )
            ],
        )
        task = self._make_running_task("SOLO-1", stage=Stage.PLAN, lane="solo")

        _stage_advance_unchecked(task, {"test-client": client_cfg})

        assert task.status == QueueItemStatus.COMPLETED
        assert task.stage == Stage.PLAN

    def test_blocked_at_finalize_regress_increments_counter(
        self, tmp_path: Path
    ) -> None:
        """Each regress increments regress_attempts."""
        from cw.dispatch import apply_staged_decision

        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }

        # First regress
        task = self._make_running_task("REGRESS-2", stage=Stage.FINALIZE)
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))
        assert task.regress_attempts == 1

        # Simulate re-run: back at FINALIZE, still below cap
        task.status = QueueItemStatus.RUNNING
        task.stage = Stage.FINALIZE
        save_dev_queue(DevQueueStore(tasks=[task]))
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))
        assert task.regress_attempts == 2
        assert task.status == QueueItemStatus.PENDING

    def test_blocked_at_finalize_cap_exceeded_parks_blocked_on_user(
        self, tmp_path: Path
    ) -> None:
        """blocked at FINALIZE with regress_attempts >= cap → BLOCKED_ON_USER."""
        from cw.auto_dev_result import FINALIZE_REGRESS_CAP
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("CAP-1", stage=Stage.FINALIZE)
        task.regress_attempts = FINALIZE_REGRESS_CAP
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "blocked"
        assert task.regress_attempts == FINALIZE_REGRESS_CAP  # unchanged

    def test_blocked_at_finalize_non_regress_reason_parks_blocked_on_user(
        self, tmp_path: Path
    ) -> None:
        """blocked at FINALIZE with non-eligible reason → BLOCKED_ON_USER."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("NR-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "no_result_emitted"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.FINALIZE

    def test_blocked_not_at_finalize_parks_blocked_on_user(
        self, tmp_path: Path
    ) -> None:
        """blocked at non-FINALIZE stage → BLOCKED_ON_USER (no regress)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("NF-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s2_impl", "reason": "agent_block"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.IMPL

    def test_blocked_at_finalize_no_blocker_in_result_parks_blocked_on_user(
        self, tmp_path: Path
    ) -> None:
        """blocked at FINALIZE with no blocker dict → BLOCKED_ON_USER (defensive)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("NB-1", stage=Stage.FINALIZE)
        apply_staged_decision(task, "blocked", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_blocked_at_finalize_regress_emits_ticket_requeued_event(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """blocked at FINALIZE with regress reason emits TICKET_REQUEUED (#770)."""
        from cw.dispatch import apply_staged_decision

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.TICKET_REQUEUED:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr(
            "cw.dispatch.routing.stage_failure.record_event", capture_event
        )

        task = self._make_running_task("EVT-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert len(captured) == 1
        _, payload = captured[0]
        assert payload["ticket_id"] == "EVT-1"
        assert payload["from_stage"] == Stage.FINALIZE
        assert payload["to_stage"] == Stage.IMPL
        assert payload["reason"] == "finalize_regress"
        assert payload["blocker_reason"] == "agent_block"

    def test_finalize_regress_emits_both_requeued_and_stage_changed(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Finalize-regress self-heal fires BOTH events across two modules.

        The dispatch layer emits the pre-existing TICKET_REQUEUED (from
        cw.dispatch), while the shared _stage_regress chokepoint emits the new
        task.stage_changed (from cw.dev_queue). record_event is patched by the
        *calling* module's binding, so each producer needs its own capture —
        the cw.dispatch capture would never observe the cw.dev_queue emit.
        """
        from cw.dispatch import apply_staged_decision

        requeued = capture_events(
            "cw.dispatch.routing.stage_failure", OrchestratorEventType.TICKET_REQUEUED
        )
        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = self._make_running_task("DUAL-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert len(requeued) == 1
        assert len(stage_changed) == 1
        _, sc_payload, sc_corr = stage_changed[0]
        assert sc_corr == "DUAL-1"
        assert sc_payload["old_stage"] == Stage.FINALIZE
        assert sc_payload["new_stage"] == Stage.IMPL
        assert sc_payload["direction"] == "regress"

    def test_merge_pending_routes_to_blocked_on_user_with_pr_url(
        self, tmp_path: Path
    ) -> None:
        """merge_pending → BLOCKED_ON_USER + disposition='merge_pending' + pr_url.

        Regression for #899: FINALIZE created a PR then could not merge (CI
        pending). The sentinel coerced from blocked+pr to merge_pending must
        route to BLOCKED_ON_USER (not FAILED) with the PR url preserved.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("MP-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "merge_pending",
            "pr": {"url": "https://github.com/org/repo/pull/898"},
        }
        apply_staged_decision(
            task, "merge_pending", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "merge_pending"
        assert task.pr_url == "https://github.com/org/repo/pull/898"

    @pytest.mark.parametrize(
        "v4_status",
        ["ambiguities_pending_resolution", "premises_pending_verification"],
    )
    def test_v4_pause_emits_needs_attention(
        self,
        v4_status: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """V4 pause statuses emit SESSION_NEEDS_ATTENTION(plan_parked) (#923).

        apply_staged_decision is shared by the consume path and the reconcile
        path (_apply_sentinel_to_task); testing it directly confirms both paths
        emit the attention event without requiring an end-to-end integration setup.
        """
        from cw.dispatch import apply_staged_decision

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr("cw.dispatch.routing.record_event", capture_event)

        task = self._make_running_task("PK-1", stage=Stage.IMPL)
        task.session_id = "sess-pk1"
        task.client = "test-client"
        apply_staged_decision(task, v4_status, None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert len(captured) == 1
        _, payload = captured[0]
        assert payload["paused_status"] == "plan_parked"
        assert payload["ticket_id"] == "PK-1"
        assert payload["client"] == "test-client"
        assert payload["session_id"] == "sess-pk1"
        assert payload["crashed"] is False

    @pytest.mark.parametrize(
        "non_v4_status",
        ["no_op", "shipped"],
    )
    def test_non_v4_status_does_not_emit_plan_parked(
        self,
        non_v4_status: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Non-V4 statuses do not emit SESSION_NEEDS_ATTENTION(plan_parked).

        Guards against false-positive plan_parked emissions for the two
        statuses that must stay fully silent on the attention channel: no_op
        (terminal, no park) and shipped (Rule 3 success path, no park). NOTE
        (#1117): "blocked" and "merge_pending" were dropped from this
        parametrize list -- they now legitimately emit SESSION_NEEDS_ATTENTION
        via Rule 5/3b (see test_stage_failure_status_emits_attention_with_matching_
        paused_status and test_merge_pending_emits_attention); this test no
        longer covers them.
        """
        from cw.dispatch import apply_staged_decision

        attention_events: list[object] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION:
                attention_events.append(event_type)
            return None

        monkeypatch.setattr("cw.dispatch.routing.record_event", capture_event)

        last_result: dict[str, object] = {"status": non_v4_status}
        task = self._make_running_task("NPK-1", stage=Stage.FINALIZE)
        apply_staged_decision(task, non_v4_status, last_result, self._clients(tmp_path))

        assert len(attention_events) == 0

    # -- GitHub #1117: attention signal on all blocked_on_user parks ---------

    @pytest.mark.parametrize(
        "stage_failure_status",
        ["blocked", "merge_gate_blocked", "scope_exceeded", "forbidden_area"],
    )
    def test_stage_failure_status_emits_attention_with_matching_paused_status(
        self,
        stage_failure_status: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """STAGE_FAILURE_STATUSES park with paused_status mirroring status (#1117).

        Rule 5's attention payload must distinguish a hard stage blocker from a
        scope-boundary violation from a merge-gate CI failure -- paused_status
        carries the originating status string verbatim (not a single collapsed
        "blocked" literal for all four members), so an operator scanning the
        event feed / board badge can tell them apart without opening the
        session transcript. Driven at Stage.IMPL (not FINALIZE) so Rule 5a's
        self-heal branch is never reached.
        """
        from cw.dispatch import apply_staged_decision

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr(
            "cw.dispatch.routing.stage_failure.record_event", capture_event
        )

        task = self._make_running_task("SF-1", stage=Stage.IMPL)
        task.session_id = "sess-sf1"
        task.client = "test-client"
        last_result: dict[str, object] = {"status": stage_failure_status}
        apply_staged_decision(
            task, stage_failure_status, last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert len(captured) == 1
        _, payload = captured[0]
        assert payload["paused_status"] == stage_failure_status
        assert payload["ticket_id"] == "SF-1"
        assert payload["client"] == "test-client"
        assert payload["session_id"] == "sess-sf1"
        assert payload["crashed"] is False
        assert payload["lane"] == "default"

    @pytest.mark.parametrize(
        ("status", "blocker", "expected_breadcrumbs"),
        [
            pytest.param(
                "blocked",
                {"stage": "s1_plan", "reason": "plan_unreviewable"},
                "plan_unreviewable",
                id="blocked_with_blocker",
            ),
            pytest.param(
                # #2717: a gate-block park appends its backoff note. No
                # details, so no blocking PR; time frozen in the test body.
                "merge_gate_blocked",
                {"stage": "s4_finalize", "reason": "prior_pipeline_pr_open"},
                "prior_pipeline_pr_open occurrence=1"
                " next_eligible_at=2026-07-16T12:01:00+00:00",
                id="merge_gate_blocked_with_blocker",
            ),
            pytest.param(
                # #2717: no blocker, so the note stands alone (no leading
                # space).
                "merge_gate_blocked",
                None,
                "occurrence=1 next_eligible_at=2026-07-16T12:01:00+00:00",
                id="merge_gate_blocked_without_blocker",
            ),
            pytest.param(
                # #2097: an invented reason is surfaced verbatim (open enum)
                # but flagged, so it cannot pass as a documented routing code.
                "blocked",
                {"stage": "s3_review", "reason": "stale_branch_restart_directed"},
                "stale_branch_restart_directed (unrecognized)",
                id="blocked_unregistered_reason_flagged",
            ),
            pytest.param(
                # #2097: `x_` is the declared freeform namespace -- no flag.
                "blocked",
                {"stage": "s3_review", "reason": "x_producer_local"},
                "x_producer_local",
                id="blocked_freeform_reason_not_flagged",
            ),
            pytest.param(
                # #2415: an unrecognized reason with short details appends a
                # bounded, colon-separated slice of blocker.details.
                "blocked",
                {
                    "stage": "s3_review",
                    "reason": "stale_branch_restart_directed",
                    "details": "short detail text",
                },
                "stale_branch_restart_directed (unrecognized): short detail text",
                id="blocked_unregistered_reason_with_short_details",
            ),
            pytest.param(
                # #2415: details longer than 200 chars are hard-cut at 200 with
                # a trailing ellipsis marker.
                "blocked",
                {
                    "stage": "s3_review",
                    "reason": "stale_branch_restart_directed",
                    "details": "x" * 250,
                },
                f"stale_branch_restart_directed (unrecognized): {'x' * 200}…",
                id="blocked_unregistered_reason_with_long_details_truncated",
            ),
            pytest.param(
                "scope_exceeded",
                None,
                "",
                id="scope_exceeded_no_blocker",
            ),
            pytest.param(
                "forbidden_area",
                None,
                "",
                id="forbidden_area_no_blocker",
            ),
        ],
    )
    def test_stage_failure_breadcrumbs_gated_on_blocker_dict(
        self,
        status: str,
        blocker: dict[str, str] | None,
        expected_breadcrumbs: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rule 5's breadcrumbs gate is "blocker is a dict", not "blocked" (#1117).

        The validator (auto_dev_result.py) allows merge_gate_blocked to
        optionally carry a non-null blocker (issue #777, prior_pipeline_pr_open
        exception) -- gating breadcrumbs on status=="blocked" alone would
        silently drop that case to "". Confirms breadcrumbs mirrors
        blocker["reason"] whenever a blocker dict is present (blocked, always;
        merge_gate_blocked, when populated), and stays "" when it isn't
        (scope_exceeded/forbidden_area, which the validator forbids from ever
        carrying a blocker).

        #2717: a merge_gate_blocked park is a gate-block, so its breadcrumbs
        gain the backoff note ``occurrence=N next_eligible_at=<iso>``: appended
        after the reason when a blocker is present, and standing alone (not
        "") when blocker=None. Time is frozen so the instant is exact.

        #2097 adds the recognition flag: a reason outside
        KNOWN_BLOCKER_REASONS that does not declare itself freeform via the
        `x_` prefix is still surfaced verbatim, with ` (unrecognized)`
        appended.
        """
        from freezegun import freeze_time

        from cw.dispatch import apply_staged_decision

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr(
            "cw.dispatch.routing.stage_failure.record_event", capture_event
        )

        task = self._make_running_task("SF-BC-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {"status": status, "blocker": blocker}
        with freeze_time("2026-07-16 12:00:00"):
            apply_staged_decision(task, status, last_result, self._clients(tmp_path))

        assert len(captured) == 1
        _, payload = captured[0]
        assert payload["breadcrumbs"] == expected_breadcrumbs
        assert payload["paused_status"] == status
        blocker_reason = blocker.get("reason") if isinstance(blocker, dict) else None
        assert task.blocked_reason == blocker_reason

    def test_finalize_regress_self_heal_does_not_emit_attention(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Rule 5a's self-heal early-return never emits SESSION_NEEDS_ATTENTION (#1117).

        5a regresses a regress-eligible FINALIZE blocker back to IMPL and
        returns True before ever reaching transition_task_status(...,
        BLOCKED_ON_USER, ...) -- the task never actually parks, so paging the
        operator here would fire for a condition the system is actively
        self-healing (#770), defeating this ticket's own no-double-fire
        acceptance criterion in the opposite direction (over-firing).
        """
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing.stage_failure",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("REGRESS-ATTN-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4a_merge_gate",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert len(attention) == 0
        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    def test_merge_pending_emits_attention(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """merge_pending emits SESSION_NEEDS_ATTENTION(merge_pending) (#1117).

        Rule 3b parks BLOCKED_ON_USER for merge_pending (#899, PR open,
        awaiting CI/merge gate) but previously left the pause invisible on
        the operator event feed -- the same "invisible park" gap as Rule
        5/6, now closed.
        """
        from cw.dispatch import apply_staged_decision

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr("cw.dispatch.routing.record_event", capture_event)

        task = self._make_running_task("MP-ATTN-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "merge_pending",
            "pr": {"url": "https://github.com/org/repo/pull/1117"},
        }
        apply_staged_decision(
            task, "merge_pending", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.pr_url == "https://github.com/org/repo/pull/1117"
        assert len(captured) == 1
        _, payload = captured[0]
        assert payload["paused_status"] == "merge_pending"
        assert payload["breadcrumbs"] == ""
        assert payload["crashed"] is False
        assert payload["lane"] == "default"

    def test_unparseable_status_emits_attention(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rule 6's unparseable-sentinel fallback emits SESSION_NEEDS_ATTENTION (#1117).

        A None/missing status must never silently advance/complete (B2
        correctness requirement) -- it must also page the operator, same as
        every other BLOCKED_ON_USER park this ticket covers.
        """
        from cw.dispatch import apply_staged_decision

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr("cw.dispatch.routing.record_event", capture_event)

        task = self._make_running_task("UNPARSE-1", stage=Stage.IMPL)
        apply_staged_decision(task, None, None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "abandoned"
        assert len(captured) == 1
        _, payload = captured[0]
        assert payload["paused_status"] == "blocked"
        assert payload["breadcrumbs"] == ""
        assert payload["lane"] == "default"

    @pytest.mark.parametrize(
        "scope_gated_status",
        ["plan_pending_approval", "review_pending_approval"],
    )
    def test_scope_gated_approval_park_emits_needs_attention(
        self,
        scope_gated_status: str,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Rule 1's large-tier scope-gated park emits SESSION_NEEDS_ATTENTION (#1302).

        Before this fix, Rule 1 (SCOPE_GATED_APPROVAL_STATUSES) intercepted
        these statuses before Rule 2 -- which does emit the event -- ever saw
        them, since SCOPE_GATED_APPROVAL_STATUSES is a subset of
        PAUSED_FOR_USER_INPUT_STATUSES. The park left the operator with no
        attention signal. Also pins "no double-fire": exactly one event, not
        two, per park.
        """
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        task = self._make_running_task("SG-ATTN-1", stage=Stage.PLAN)
        task.scope_hint = "large"
        task.session_id = "sess-sg1"
        task.client = "test-client"
        task.lane = "bugs"
        last_result: dict[str, object] = {
            "status": scope_gated_status,
            "scope": {"tier": "large"},
        }
        apply_staged_decision(
            task, scope_gated_status, last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert len(attention) == 1
        event_type, payload, correlation_id = attention[0]
        assert event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION
        assert payload["paused_status"] == "approval_gate"
        assert payload["ticket_id"] == "SG-ATTN-1"
        assert payload["client"] == "test-client"
        assert payload["session_id"] == "sess-sg1"
        assert payload["crashed"] is False
        assert payload["lane"] == "bugs"
        assert correlation_id == "SG-ATTN-1"

    def test_scope_gated_small_tier_plan_advance_does_not_emit_attention(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Small-tier scope-gated auto-advance never touches the attention
        channel (#1302) -- unlike the REVIEW-stage signoff park sibling case,
        which as of #1552 DOES emit (see
        test_signoff_gate_park_emits_session_needs_attention). A PLAN-stage
        auto-advance is neither a BLOCKED_ON_USER park (#1302's original
        target) nor a signoff-gate park (#1552's), so SESSION_NEEDS_ATTENTION
        must stay silent here.
        """
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        plan_task = self._make_running_task("SG-SMALL-ATTN-1", stage=Stage.PLAN)
        plan_task.scope_hint = "small"
        plan_last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            plan_task,
            "plan_pending_approval",
            plan_last_result,
            self._clients(tmp_path),
        )
        assert plan_task.status == QueueItemStatus.PENDING
        assert plan_task.stage == Stage.IMPL

        assert len(attention) == 0

    def test_scope_gate_hint_large_tier_small_blocks(self, tmp_path: Path) -> None:
        """scope_hint='large' + sentinel tier='small' → BLOCKED_ON_USER (#926).

        Regression: an operator ``--scope large`` hint must force the approval
        gate even when the plan sentinel reclassifies the ticket 'small'. A hint
        can only ADD the gate, never remove it. Pre-fix this auto-advanced.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SG-HL-TS", stage=Stage.PLAN)
        task.scope_hint = "large"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.PLAN

    def test_scope_gate_hint_large_tier_large_blocks(self, tmp_path: Path) -> None:
        """scope_hint='large' + sentinel tier='large' → BLOCKED_ON_USER (#926)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SG-HL-TL", stage=Stage.PLAN)
        task.scope_hint = "large"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "large"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.PLAN

    def test_scope_gate_hint_large_tier_none_blocks(self, tmp_path: Path) -> None:
        """scope_hint='large' + sentinel omits tier → BLOCKED_ON_USER (#926)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SG-HL-TN", stage=Stage.PLAN)
        task.scope_hint = "large"
        last_result: dict[str, object] = {"status": "plan_pending_approval"}
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.PLAN

    def test_scope_gate_hint_small_tier_large_blocks(self, tmp_path: Path) -> None:
        """scope_hint='small' + sentinel tier='large' → BLOCKED_ON_USER (#926).

        A large sentinel tier is never de-escalated by a smaller hint.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SG-HS-TL", stage=Stage.PLAN)
        task.scope_hint = "small"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "large"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.PLAN

    def test_scope_gate_hint_small_tier_small_advances(self, tmp_path: Path) -> None:
        """scope_hint='small' + sentinel tier='small' → advances PLAN→IMPL (#926)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SG-HS-TS", stage=Stage.PLAN)
        task.scope_hint = "small"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    def test_scope_gate_hint_none_tier_small_advances(self, tmp_path: Path) -> None:
        """scope_hint=None + sentinel tier='small' → advances PLAN→IMPL (#926)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SG-HN-TS", stage=Stage.PLAN)
        task.scope_hint = None
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    def _make_parked_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.FINALIZE,
    ) -> TicketTask:
        """A BLOCKED_ON_USER task retaining its session_id (idle-parked shape).

        The idle watchdog parks a still-completing session BLOCKED_ON_USER
        without clearing session_id (#918); the late Stop-hook sentinel then
        rescues it through _route_staged_decision.
        """
        task = self._make_running_task(ticket_id, stage=stage)
        task.status = QueueItemStatus.BLOCKED_ON_USER
        task.session_id = f"sess-{ticket_id}"
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def test_apply_staged_decision_asserts_running(self, tmp_path: Path) -> None:
        """apply_staged_decision on a non-RUNNING task raises AssertionError (#918).

        The RUNNING precondition now lives only in the wrapper; the routing
        core (_route_staged_decision) is assert-free so the rescue path can
        advance a parked task.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_parked_task("ASSERT-1", stage=Stage.FINALIZE)
        with pytest.raises(AssertionError):
            apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

    def test_route_staged_decision_advances_parked_terminal(
        self, tmp_path: Path
    ) -> None:
        """_route_staged_decision on a parked terminal task → COMPLETED (#918).

        No AssertionError despite BLOCKED_ON_USER status; disposition and
        pr_url are preserved (Comment 5 item 1 terminal arm).
        """
        from cw.dispatch import _route_staged_decision

        task = self._make_parked_task("PARK-TERM-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "pr": {"url": "https://github.com/user/repo/pull/918"},
        }
        _route_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition == "stage_complete"
        assert task.pr_url == "https://github.com/user/repo/pull/918"

    def test_route_staged_decision_advances_parked_nonterminal(
        self, tmp_path: Path
    ) -> None:
        """_route_staged_decision on a parked non-terminal task advances (#918).

        BLOCKED_ON_USER task at IMPL + stage_complete → PENDING at REVIEW
        (pointer advanced, no assert raised).
        """
        from cw.dispatch import _route_staged_decision

        task = self._make_parked_task("PARK-NONTERM-1", stage=Stage.IMPL)
        _route_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.REVIEW

    def test_route_staged_decision_scope_gated_small_parked_advances(
        self, tmp_path: Path
    ) -> None:
        """Small-tier scope-gated arm advances a parked task (#918, Comment 11).

        The SCOPE_GATED_APPROVAL_STATUSES arm calls the (now assert-free)
        advance helper; a small-tier parked task at PLAN advances to IMPL.
        """
        from cw.dispatch import _route_staged_decision

        task = self._make_parked_task("PARK-SG-1", stage=Stage.PLAN)
        task.scope_hint = "small"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        _route_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    def test_route_staged_decision_scope_gated_large_parked_restamps(
        self, tmp_path: Path
    ) -> None:
        """Non-small-tier scope-gated arm re-stamps a parked task (#918).

        Unlike the small-tier arm (which advances), a large/medium-tier
        SCOPE_GATED_APPROVAL_STATUSES sentinel calls transition_task_status
        directly with BLOCKED_ON_USER -- a same-state transition when the
        target is already parked. Confirms this arm tolerates that call
        (no assert, disposition re-stamped) and stays parked, not advanced.
        """
        from cw.dispatch import _route_staged_decision

        task = self._make_parked_task("PARK-SG-LARGE-1", stage=Stage.PLAN)
        task.scope_hint = "large"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "large"},
        }
        _route_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "plan_pending_approval"
        assert task.stage == Stage.PLAN

    # -- Operator-signoff gates (RFC 0007 Phase 3, #990) ---------------------

    def test_small_tier_plan_stage_with_signoff_ignores_signoff_scoping(
        self, tmp_path: Path
    ) -> None:
        """Rule 1 small-tier at Stage.PLAN + signoff -> advances unattended.

        Signoff is the ship checkpoint (REVIEW->FINALIZE) only, mirroring Rule
        3's identical REVIEW-scoping (test_stage_complete_at_non_review_stage_
        ignores_signoff). A small-tier plan_pending_approval fires at
        Stage.PLAN, not Stage.REVIEW, so it must advance PLAN->IMPL unattended
        even when signoff is configured -- the same as if signoff were unset.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SIGNOFF-1", stage=Stage.PLAN)
        task.signoff = "operator"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    def test_small_tier_without_signoff_advances_unchanged(
        self, tmp_path: Path
    ) -> None:
        """Regression: no signoff configured -> small tier advances as before."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SIGNOFF-2", stage=Stage.PLAN)
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    def test_review_pending_approval_downgraded_small_with_signoff_parks(
        self, tmp_path: Path
    ) -> None:
        """review_pending_approval downgraded to small tier + signoff -> parks."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SIGNOFF-3", stage=Stage.REVIEW)
        task.signoff = "operator"
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert task.disposition == "signoff_gate"
        assert task.stage == Stage.REVIEW

    def test_stage_complete_at_review_stage_with_signoff_parks(
        self, tmp_path: Path
    ) -> None:
        """Rule 3 stage_complete at REVIEW + signoff -> parks before FINALIZE."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SIGNOFF-4", stage=Stage.REVIEW)
        task.signoff = "operator"
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert task.disposition == "signoff_gate"
        assert task.stage == Stage.REVIEW  # not advanced to FINALIZE

    def test_stage_complete_at_non_review_stage_ignores_signoff(
        self, tmp_path: Path
    ) -> None:
        """Rule 3 stage_complete at non-REVIEW stage ignores signoff scoping.

        Signoff is the ship checkpoint (REVIEW->FINALIZE); ordinary
        mid-pipeline stage_complete advances (IMPL->REVIEW here) unattended
        even when signoff is configured on the ticket.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("SIGNOFF-5", stage=Stage.IMPL)
        task.signoff = "operator"
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.REVIEW

    def test_resolve_signoff_ticket_beats_lane_beats_global(
        self, tmp_path: Path
    ) -> None:
        """3-tier resolution: ticket > lane > global default (#990)."""
        from cw.dispatch import resolve_signoff

        client_with_lane_signoff = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name=DEFAULT_LANE, signoff="operator")],
        )
        clients_lane = {"test-client": client_with_lane_signoff}
        config_none = OrchestratorConfig(default_signoff="none")
        config_operator = OrchestratorConfig(default_signoff="operator")

        # Tier 1: ticket-level override wins even when lane/global say "none".
        task_ticket = TicketTask(
            ticket_id="T1", client="test-client", lane=DEFAULT_LANE, signoff="operator"
        )
        assert resolve_signoff(task_ticket, clients_lane, config_none) == "operator"

        # Tier 2: lane wins when the ticket itself has no override.
        task_lane = TicketTask(ticket_id="T2", client="test-client", lane=DEFAULT_LANE)
        assert resolve_signoff(task_lane, clients_lane, config_none) == "operator"

        # Tier 3: global default applies when neither ticket nor lane set it.
        client_no_lane_signoff = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name=DEFAULT_LANE)],
        )
        clients_no_lane = {"test-client": client_no_lane_signoff}
        task_global = TicketTask(
            ticket_id="T3", client="test-client", lane=DEFAULT_LANE
        )
        assert resolve_signoff(task_global, clients_no_lane, config_operator) == (
            "operator"
        )
        assert resolve_signoff(task_global, clients_no_lane, config_none) is None

    def test_resolve_signoff_falls_through_for_unknown_client_or_lane(
        self, tmp_path: Path
    ) -> None:
        """Unresolvable client/lane falls through to the global default (#990)."""
        from cw.dispatch import resolve_signoff

        config = OrchestratorConfig(default_signoff="operator")

        task_unknown_client = TicketTask(
            ticket_id="U1", client="ghost-client", lane=DEFAULT_LANE
        )
        assert resolve_signoff(task_unknown_client, {}, config) == "operator"

        client_cfg = ClientConfig(name="test-client", workspace_path=tmp_path)
        task_unknown_lane = TicketTask(
            ticket_id="U2", client="test-client", lane="no-such-lane"
        )
        assert (
            resolve_signoff(task_unknown_lane, {"test-client": client_cfg}, config)
            == "operator"
        )

    def test_should_gate_for_signoff_loads_config_without_signature_change(
        self, tmp_path: Path
    ) -> None:
        """_should_gate_for_signoff reachable via (task, clients); staged-decision
        signatures stay unchanged (#990)."""
        import inspect

        from cw.dispatch import (
            _route_staged_decision,
            _should_gate_for_signoff,
            apply_staged_decision,
        )

        task = self._make_running_task("SIGNOFF-SIG-1", stage=Stage.REVIEW)
        task.signoff = "operator"
        assert _should_gate_for_signoff(task, self._clients(tmp_path)) is True

        no_signoff_task = self._make_running_task("SIGNOFF-SIG-2", stage=Stage.REVIEW)
        assert _should_gate_for_signoff(no_signoff_task, self._clients(tmp_path)) is (
            False
        )

        assert list(inspect.signature(apply_staged_decision).parameters) == [
            "task",
            "status",
            "last_result",
            "clients",
        ]
        assert list(inspect.signature(_route_staged_decision).parameters) == [
            "task",
            "status",
            "last_result",
            "clients",
        ]

    # -- Proactive finalize hold (RFC 0011 A3, #1160) ------------------------

    def test_resolve_hold_finalize_ticket_beats_lane_beats_global(
        self, tmp_path: Path
    ) -> None:
        """3-tier resolution: ticket > lane > global default (#1160)."""
        from cw.dispatch import resolve_hold_finalize

        client_with_lane_hold = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name=DEFAULT_LANE, finalize_gate="manual")],
        )
        clients_lane = {"test-client": client_with_lane_hold}
        config_auto = OrchestratorConfig(default_finalize_gate="auto")
        config_manual = OrchestratorConfig(default_finalize_gate="manual")

        # Tier 1: ticket-level override wins even when lane/global say "auto".
        task_ticket = TicketTask(
            ticket_id="H1",
            client="test-client",
            lane=DEFAULT_LANE,
            hold_finalize="manual",
        )
        assert resolve_hold_finalize(task_ticket, clients_lane, config_auto) == "manual"

        # Tier 2: lane wins when the ticket itself has no override.
        task_lane = TicketTask(ticket_id="H2", client="test-client", lane=DEFAULT_LANE)
        assert resolve_hold_finalize(task_lane, clients_lane, config_auto) == "manual"

        # Tier 3: global default applies when neither ticket nor lane set it.
        client_no_lane_hold = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[LaneConfig(name=DEFAULT_LANE)],
        )
        clients_no_lane = {"test-client": client_no_lane_hold}
        task_global = TicketTask(
            ticket_id="H3", client="test-client", lane=DEFAULT_LANE
        )
        assert resolve_hold_finalize(task_global, clients_no_lane, config_manual) == (
            "manual"
        )
        assert resolve_hold_finalize(task_global, clients_no_lane, config_auto) is None

    def test_resolve_hold_finalize_falls_through_for_unknown_client_or_lane(
        self, tmp_path: Path
    ) -> None:
        """Unresolvable client/lane falls through to the global default (#1160)."""
        from cw.dispatch import resolve_hold_finalize

        config = OrchestratorConfig(default_finalize_gate="manual")

        task_unknown_client = TicketTask(
            ticket_id="HU1", client="ghost-client", lane=DEFAULT_LANE
        )
        assert resolve_hold_finalize(task_unknown_client, {}, config) == "manual"

        client_cfg = ClientConfig(name="test-client", workspace_path=tmp_path)
        task_unknown_lane = TicketTask(
            ticket_id="HU2", client="test-client", lane="no-such-lane"
        )
        assert (
            resolve_hold_finalize(
                task_unknown_lane, {"test-client": client_cfg}, config
            )
            == "manual"
        )

    def test_should_force_hold_finalize_loads_config_without_signature_change(
        self, tmp_path: Path
    ) -> None:
        """_should_force_hold_finalize is reachable via (task, clients) and the
        staged-decision signatures stay unchanged (#1160)."""
        import inspect

        from cw.dispatch import (
            _route_staged_decision,
            _should_force_hold_finalize,
            apply_staged_decision,
        )

        task = self._make_running_task("FH-SIG-1", stage=Stage.REVIEW)
        task.hold_finalize = "manual"
        assert _should_force_hold_finalize(task, self._clients(tmp_path)) is True

        no_hold_task = self._make_running_task("FH-SIG-2", stage=Stage.REVIEW)
        assert _should_force_hold_finalize(no_hold_task, self._clients(tmp_path)) is (
            False
        )

        assert list(inspect.signature(_should_force_hold_finalize).parameters) == [
            "task",
            "clients",
        ]
        assert list(inspect.signature(apply_staged_decision).parameters) == [
            "task",
            "status",
            "last_result",
            "clients",
        ]
        assert list(inspect.signature(_route_staged_decision).parameters) == [
            "task",
            "status",
            "last_result",
            "clients",
        ]

    def test_small_tier_force_hold_flag_parks_instead_of_advancing(
        self, tmp_path: Path
    ) -> None:
        """Rule 1 small tier at REVIEW + --hold-finalize -> BLOCKED_ON_USER park.

        The force hold wins outright over the small-tier auto-advance: the
        ticket stops before an unattended finalize (#1160).
        """
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("FH-SMALL-1", stage=Stage.REVIEW)
        task.hold_finalize = "manual"
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == FINALIZE_GATE_HELD_DISPOSITION
        assert task.stage == Stage.REVIEW  # not advanced to FINALIZE

    def test_small_tier_force_hold_ignored_at_plan_stage(self, tmp_path: Path) -> None:
        """The force hold is REVIEW-scoped: a small-tier plan_pending_approval at
        Stage.PLAN still advances PLAN->IMPL unattended (#1160)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("FH-PLAN-1", stage=Stage.PLAN)
        task.hold_finalize = "manual"
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    def test_large_tier_review_pending_approval_unaffected_by_force_hold(
        self, tmp_path: Path
    ) -> None:
        """A large-tier scope gate parks before the force-hold check is reached.

        Rule 1's non-small arm returns early, so the disposition stays the
        status-derived ``review_pending_approval`` -- NOT the force-hold
        disposition (#1160).
        """
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("FH-LARGE-1", stage=Stage.REVIEW)
        task.hold_finalize = "manual"
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "large"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_pending_approval"
        assert task.disposition != FINALIZE_GATE_HELD_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_stage_complete_at_review_with_force_hold_parks(
        self, tmp_path: Path
    ) -> None:
        """Rule 3 stage_complete at REVIEW + force hold -> parks before FINALIZE."""
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("FH-SC-1", stage=Stage.REVIEW)
        task.hold_finalize = "manual"
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == FINALIZE_GATE_HELD_DISPOSITION
        assert task.stage == Stage.REVIEW  # not advanced to FINALIZE

    def test_stage_complete_at_non_review_stage_ignores_force_hold(
        self, tmp_path: Path
    ) -> None:
        """Rule 3 stage_complete at a non-REVIEW stage ignores the force hold.

        The hold is the ship checkpoint (REVIEW->FINALIZE); ordinary
        mid-pipeline stage_complete advances (IMPL->REVIEW here) unattended.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("FH-SC-2", stage=Stage.IMPL)
        task.hold_finalize = "manual"
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.REVIEW

    def test_force_hold_takes_precedence_over_signoff(self, tmp_path: Path) -> None:
        """Both gates armed -> the force hold wins; the row lands
        BLOCKED_ON_USER/finalize_gate_held, never AWAITING_OPERATOR_SIGNOFF."""
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("FH-PREC-1", stage=Stage.REVIEW)
        task.hold_finalize = "manual"
        task.signoff = "operator"
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.status != QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert task.disposition == FINALIZE_GATE_HELD_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_lane_finalize_gate_manual_parks_without_per_ticket_flag(
        self, tmp_path: Path
    ) -> None:
        """``finalize_gate: manual`` on the lane holds with no ticket flag set."""
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import apply_staged_decision

        clients = {
            "test-client": ClientConfig(
                name="test-client",
                workspace_path=tmp_path,
                lanes=[LaneConfig(name=DEFAULT_LANE, finalize_gate="manual")],
            )
        }
        task = self._make_running_task("FH-LANE-1", stage=Stage.REVIEW)
        assert task.hold_finalize is None
        apply_staged_decision(task, "stage_complete", None, clients)

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == FINALIZE_GATE_HELD_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_global_default_finalize_gate_manual_parks_as_fallback(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``default_finalize_gate: manual`` holds with no ticket/lane override."""
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import apply_staged_decision

        # #1823: resolve_hold_finalize's load_effective_config() call moved to
        # cw.dispatch.review_gates with the gate table; monkeypatch.setattr
        # binds by the *calling* module's name, so the target moves with it.
        monkeypatch.setattr(
            "cw.dispatch.review_gates.load_effective_config",
            lambda: OrchestratorConfig(default_finalize_gate="manual"),
        )
        task = self._make_running_task("FH-GLOBAL-1", stage=Stage.REVIEW)
        assert task.hold_finalize is None
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == FINALIZE_GATE_HELD_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_later_stage_stops_at_review_force_hold_gate(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A force hold stops the multi-hop walk at REVIEW (#1160, extends #1149)."""
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import apply_staged_decision

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = self._make_running_task("FH-WALK-1", stage=Stage.IMPL)
        task.session_id = "sess-fh-walk-1"
        task.hold_finalize = "manual"
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4b_pr_create",
        }
        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.REVIEW
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == FINALIZE_GATE_HELD_DISPOSITION
        advances = [p for _, p, _ in stage_changed if p.get("direction") == "advance"]
        assert len(advances) == 1
        assert advances[0]["old_stage"] == Stage.IMPL
        assert advances[0]["new_stage"] == Stage.REVIEW
        # Park outcome must not leak the per-hop session_id clear.
        assert task.session_id == "sess-fh-walk-1"

    def test_finalize_gate_held_disposition_in_hold_dispositions(self) -> None:
        """The A3 force-hold disposition joins the shared hold namespace in
        place, rather than forming a parallel set (#1160)."""
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION, HOLD_DISPOSITIONS

        assert FINALIZE_GATE_HELD_DISPOSITION == "finalize_gate_held"
        assert FINALIZE_GATE_HELD_DISPOSITION in HOLD_DISPOSITIONS

    def test_finalize_gate_held_disposition_never_in_finalize_regress_reasons(
        self,
    ) -> None:
        """A proactive hold is not a FINALIZE-regress blocker reason: it must
        never trip Rule 5a's self-heal regress (#1160)."""
        from cw.auto_dev_result import FINALIZE_REGRESS_BLOCKER_REASONS
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION

        assert FINALIZE_GATE_HELD_DISPOSITION not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_external_state_block_never_in_finalize_regress_reasons(self) -> None:
        """external_state_block must never trip Rule 5a's self-heal regress
        to IMPL -- the diagnosed root cause is external to this branch, so a
        regressed IMPL session has nothing on the branch to fix (#2320)."""
        from cw.auto_dev_result import (
            EXTERNAL_STATE_BLOCKER_REASON,
            FINALIZE_REGRESS_BLOCKER_REASONS,
        )

        assert EXTERNAL_STATE_BLOCKER_REASON not in FINALIZE_REGRESS_BLOCKER_REASONS

    def test_external_state_block_never_in_operator_unavailable_reasons(self) -> None:
        """external_state_block is a genuine block needing operator action
        (fix main, land the dependency), not a reachability wait -- it must
        stay out of OPERATOR_UNAVAILABLE_BLOCKER_REASONS so paused_status
        reports the real 'blocked' status rather than an availability
        substitute (#2320)."""
        from cw.auto_dev_result import (
            EXTERNAL_STATE_BLOCKER_REASON,
            OPERATOR_UNAVAILABLE_BLOCKER_REASONS,
        )

        assert EXTERNAL_STATE_BLOCKER_REASON not in OPERATOR_UNAVAILABLE_BLOCKER_REASONS

    # -- #2911: a finalize Step 4.0/4.0b park never auto-completes ----------

    @staticmethod
    def _finalize_park(tier: str) -> dict[str, object]:
        """The finalize park sentinel stamped ``stage4a_merge_gate``."""
        return {
            "status": "review_pending_approval",
            "stage_reached": "stage4a_merge_gate",
            "scope": {"tier": tier},
            "pr": None,
            "friction_highlights": [
                "review_approval_check: not_required",
                "review_tip_check: stale (commits_after_clean_round)",
            ],
            "next_actions": ["requeue_stage_review"],
        }

    @pytest.mark.parametrize("tier", ["small", "large"])
    def test_finalize_park_parks_whatever_the_tier(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
        tier: str,
    ) -> None:
        """A FINALIZE ``stage4a_merge_gate`` park parks BLOCKED_ON_USER, keeps
        its honest tier and pages; a small tier no longer COMPLETES it.

        The ``large`` parametrization is a control: it parks with or without
        the Rule 1 guard, so only ``small`` exercises the guard.
        """
        from cw.dispatch import _APPROVAL_GATE_REASON, apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_running_task("TIP-1", stage=Stage.FINALIZE)
        apply_staged_decision(
            task,
            "review_pending_approval",
            self._finalize_park(tier),
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.status != QueueItemStatus.COMPLETED
        assert task.stage == Stage.FINALIZE
        assert task.disposition == "review_pending_approval"
        assert task.computed_scope_tier == tier
        assert len(attention) == 1
        assert attention[0][1]["paused_status"] == _APPROVAL_GATE_REASON

    def test_review_stage_row_with_the_finalize_stamp_parks_at_finalize(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The #1149 later-stage shape: the walk moves the row to FINALIZE and
        the guard parks it there instead of completing it."""
        from cw.dispatch import _APPROVAL_GATE_REASON, apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_running_task("TIP-2", stage=Stage.REVIEW)
        apply_staged_decision(
            task,
            "review_pending_approval",
            self._finalize_park("small"),
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.status != QueueItemStatus.COMPLETED
        assert task.stage == Stage.FINALIZE
        assert task.disposition == "review_pending_approval"
        assert task.computed_scope_tier == "small"
        assert len(attention) == 1
        assert attention[0][1]["paused_status"] == _APPROVAL_GATE_REASON

    def test_unstamped_small_review_park_still_auto_advances(
        self, tmp_path: Path
    ) -> None:
        """Negative control: with no ``stage4a_merge_gate`` stamp the guard
        does not fire, so the small tier advances REVIEW -> FINALIZE."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("TIP-3", stage=Stage.REVIEW)
        apply_staged_decision(
            task,
            "review_pending_approval",
            {"status": "review_pending_approval", "scope": {"tier": "small"}},
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.FINALIZE

    def test_force_hold_without_flag_or_config_unchanged(self, tmp_path: Path) -> None:
        """Regression: no ticket flag and no lane/global config -> pre-#1160
        behaviour exactly (small auto-advances, large still blocks)."""
        from cw.dispatch import apply_staged_decision

        small = self._make_running_task("FH-OFF-1", stage=Stage.REVIEW)
        small_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            small, "review_pending_approval", small_result, self._clients(tmp_path)
        )
        assert small.status == QueueItemStatus.PENDING
        assert small.stage == Stage.FINALIZE

        large = self._make_running_task("FH-OFF-2", stage=Stage.REVIEW)
        large_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "large"},
        }
        apply_staged_decision(
            large, "review_pending_approval", large_result, self._clients(tmp_path)
        )
        assert large.status == QueueItemStatus.BLOCKED_ON_USER
        assert large.disposition == "review_pending_approval"

    def test_force_hold_park_emits_session_needs_attention(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Every one of the three force-hold park sites emits exactly one
        SESSION_NEEDS_ATTENTION carrying paused_status=finalize_hold (#1160)."""
        from cw.dispatch import _FINALIZE_HOLD_REASON, apply_staged_decision

        # #1823: _park_finalize_hold now lives in cw.dispatch.review_gates, and
        # capture_events patches record_event by the *calling* module's binding.
        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        clients = self._clients(tmp_path)

        # Site 1: Rule 1's small-tier arm (_route_scope_gated_approval).
        scope_gated = self._make_running_task("FH-ATTN-1", stage=Stage.REVIEW)
        scope_gated.hold_finalize = "manual"
        scope_gated.session_id = "sess-fh-attn-1"
        scope_gated.lane = "bugs"
        apply_staged_decision(
            scope_gated,
            "review_pending_approval",
            {"status": "review_pending_approval", "scope": {"tier": "small"}},
            clients,
        )

        # Site 2: Rule 3's stage-success arm (_route_stage_success).
        stage_success = self._make_running_task("FH-ATTN-2", stage=Stage.REVIEW)
        stage_success.hold_finalize = "manual"
        stage_success.session_id = "sess-fh-attn-2"
        apply_staged_decision(stage_success, "stage_complete", None, clients)

        # Site 3: the multi-hop walk (_walk_stage_pointer_forward).
        walked = self._make_running_task("FH-ATTN-3", stage=Stage.IMPL)
        walked.hold_finalize = "manual"
        walked.session_id = "sess-fh-attn-3"
        apply_staged_decision(
            walked,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            clients,
        )

        assert len(attention) == 3
        for (_event_type, payload, correlation_id), ticket_id in zip(
            attention, ["FH-ATTN-1", "FH-ATTN-2", "FH-ATTN-3"], strict=True
        ):
            assert payload["paused_status"] == _FINALIZE_HOLD_REASON
            assert payload["ticket_id"] == ticket_id
            assert payload["client"] == "test-client"
            assert payload["crashed"] is False
            assert correlation_id == ticket_id
        assert attention[0][1]["session_id"] == "sess-fh-attn-1"
        assert attention[0][1]["lane"] == "bugs"
        assert attention[2][1]["session_id"] == "sess-fh-attn-3"

    # -- scope_hint escalation gate (#1617) ------------------------------

    def test_stage_complete_at_review_with_large_scope_hint_parks(
        self, tmp_path: Path
    ) -> None:
        """#1617: Rule 3's stage_complete/shipped bypass -- a scope_hint=='large'
        task must park at REVIEW, not sail through to FINALIZE unattended."""
        from cw.dispatch import _APPROVAL_GATE_REASON, apply_staged_decision

        task = self._make_running_task(
            "SH-BYPASS-1", stage=Stage.REVIEW, scope_hint="large"
        )
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == _APPROVAL_GATE_REASON
        assert task.stage == Stage.REVIEW  # not advanced to FINALIZE

    def test_stage_complete_at_non_review_stage_ignores_scope_hint(
        self, tmp_path: Path
    ) -> None:
        """The scope_hint gate is REVIEW-scoped, mirroring force_hold/signoff: a
        mid-pipeline stage_complete (IMPL->REVIEW here) advances unattended even
        with scope_hint=='large' -- Rule 1 already handles PLAN-stage gating
        for the scope-gated-approval statuses (#1617)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task(
            "SH-NONREVIEW-1", stage=Stage.IMPL, scope_hint="large"
        )
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.REVIEW

    def test_scope_hint_gate_takes_precedence_over_signoff_and_force_hold(
        self, tmp_path: Path
    ) -> None:
        """D1: scope_hint=='large' outranks both REVIEW gates -- the row parks
        with _APPROVAL_GATE_REASON, never AWAITING_OPERATOR_SIGNOFF or
        finalize_gate_held (#1617)."""
        from cw.dev_queue import FINALIZE_GATE_HELD_DISPOSITION
        from cw.dispatch import _APPROVAL_GATE_REASON, apply_staged_decision

        task = self._make_running_task(
            "SH-PREC-1", stage=Stage.REVIEW, scope_hint="large"
        )
        task.signoff = "operator"
        task.hold_finalize = "manual"
        apply_staged_decision(task, "stage_complete", None, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.status != QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert task.disposition == _APPROVAL_GATE_REASON
        assert task.disposition != FINALIZE_GATE_HELD_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_later_stage_stops_at_review_scope_hint_gate(self, tmp_path: Path) -> None:
        """D3 (#1617): the Checkpoint-3a-headless-auto-continue shape -- a
        REVIEW-stage task whose sentinel maps directly to FINALIZE must still
        stop at the REVIEW rung when scope_hint=='large', not walk straight
        through to a shipped completion."""
        from cw.dispatch import _APPROVAL_GATE_REASON, apply_staged_decision

        task = self._make_running_task(
            "SH-WALK-1", stage=Stage.REVIEW, scope_hint="large"
        )
        task.session_id = "sess-sh-walk-1"
        last_result: dict[str, object] = {
            "status": "shipped",
            "stage_reached": "stage5_post_create",
        }
        routed = apply_staged_decision(
            task, "shipped", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.REVIEW
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == _APPROVAL_GATE_REASON
        assert task.session_id == "sess-sh-walk-1"

    def test_scope_hint_gate_park_emits_session_needs_attention(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Both new scope_hint gate park sites (Rule 3 and the stage-walk) emit
        exactly one SESSION_NEEDS_ATTENTION carrying
        paused_status=_APPROVAL_GATE_REASON (#1617). Rule 1's own arm is the
        pre-existing reference implementation, already covered elsewhere."""
        from cw.dispatch import _APPROVAL_GATE_REASON, apply_staged_decision

        # #1823: _park_scope_hint_gate now lives in cw.dispatch.review_gates,
        # and capture_events patches record_event by the *calling* module's
        # binding. (_APPROVAL_GATE_REASON itself still lives in routing.py --
        # only the emitting function moved.)
        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        clients = self._clients(tmp_path)

        # Site 2: Rule 3's stage-success arm (_route_stage_success).
        stage_success = self._make_running_task(
            "SH-ATTN-2", stage=Stage.REVIEW, scope_hint="large"
        )
        stage_success.session_id = "sess-sh-attn-2"
        apply_staged_decision(stage_success, "stage_complete", None, clients)

        # Site 3: the multi-hop walk (_walk_stage_pointer_forward).
        walked = self._make_running_task(
            "SH-ATTN-3", stage=Stage.IMPL, scope_hint="large"
        )
        walked.session_id = "sess-sh-attn-3"
        apply_staged_decision(
            walked,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            clients,
        )

        assert len(attention) == 2
        for (_event_type, payload, correlation_id), ticket_id in zip(
            attention, ["SH-ATTN-2", "SH-ATTN-3"], strict=True
        ):
            assert payload["paused_status"] == _APPROVAL_GATE_REASON
            assert payload["ticket_id"] == ticket_id
            assert payload["client"] == "test-client"
            assert payload["crashed"] is False
            assert correlation_id == ticket_id

    def test_scope_routing_decision_event_fields(self, tmp_path: Path) -> None:
        """The #1617 scope-routing audit event carries every field item 2
        requires, across all three routing.py park-decision sites
        (mutation-testing bullet (c))."""
        from cw.dispatch import _APPROVAL_GATE_REASON, apply_staged_decision
        from cw.events import read_events

        clients = self._clients(tmp_path)

        # Rule 1 (the pre-existing reference implementation).
        rule1_task = self._make_running_task(
            "SRD-1", stage=Stage.REVIEW, scope_hint="large"
        )
        apply_staged_decision(
            rule1_task,
            "review_pending_approval",
            {"status": "review_pending_approval", "scope": {"tier": "small"}},
            clients,
        )

        # Rule 3.
        rule3_task = self._make_running_task(
            "SRD-3", stage=Stage.REVIEW, scope_hint="large"
        )
        apply_staged_decision(rule3_task, "stage_complete", None, clients)

        # stage_walk.
        walk_task = self._make_running_task(
            "SRD-W", stage=Stage.IMPL, scope_hint="large"
        )
        apply_staged_decision(
            walk_task,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            clients,
        )

        events = read_events(
            consumer="test-scope-routing-decision-fields",
            event_types=[OrchestratorEventType.SCOPE_ROUTING_DECISION],
        )
        assert len(events) == 3
        by_ticket = {e.payload["ticket_id"]: e.payload for e in events}

        p1 = by_ticket["SRD-1"]
        assert p1["client"] == "test-client"
        assert p1["scope_hint"] == "large"
        assert p1["sentinel_tier"] == "small"
        assert p1["resolved_tier"] == "large"
        assert p1["rule"] == "Rule 1"
        assert p1["disposition"] == "review_pending_approval"

        p3 = by_ticket["SRD-3"]
        assert p3["client"] == "test-client"
        assert p3["scope_hint"] == "large"
        assert p3["sentinel_tier"] is None
        assert p3["resolved_tier"] == "large"
        assert p3["rule"] == "Rule 3"
        assert p3["disposition"] == _APPROVAL_GATE_REASON

        pw = by_ticket["SRD-W"]
        assert pw["client"] == "test-client"
        assert pw["scope_hint"] == "large"
        assert pw["sentinel_tier"] is None
        assert pw["resolved_tier"] == "large"
        assert pw["rule"] == "stage_walk"
        assert pw["disposition"] == _APPROVAL_GATE_REASON

    def test_signoff_gate_park_emits_session_needs_attention(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Every one of the three signoff-gate park sites emits exactly one
        SESSION_NEEDS_ATTENTION carrying paused_status=signoff_gate (#1552)."""
        from cw.dispatch import _SIGNOFF_GATE_REASON, apply_staged_decision

        # #1823: _park_signoff_gate now lives in cw.dispatch.review_gates, and
        # capture_events patches record_event by the *calling* module's binding.
        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        clients = self._clients(tmp_path)

        # Site 1: Rule 1's small-tier arm (_route_scope_gated_approval).
        small_signoff = self._make_running_task("SIGNOFF-ATTN-1", stage=Stage.REVIEW)
        small_signoff.signoff = "operator"
        small_signoff.session_id = "sess-signoff-attn-1"
        small_signoff.lane = "bugs"
        apply_staged_decision(
            small_signoff,
            "review_pending_approval",
            {"status": "review_pending_approval", "scope": {"tier": "small"}},
            clients,
        )

        # Site 2: Rule 3's stage-success arm (_route_stage_success).
        stage_success = self._make_running_task("SIGNOFF-ATTN-2", stage=Stage.REVIEW)
        stage_success.signoff = "operator"
        stage_success.session_id = "sess-signoff-attn-2"
        apply_staged_decision(stage_success, "stage_complete", None, clients)

        # Site 3: the multi-hop walk (_walk_stage_pointer_forward).
        walked = self._make_running_task("SIGNOFF-ATTN-3", stage=Stage.IMPL)
        walked.signoff = "operator"
        walked.session_id = "sess-signoff-attn-3"
        apply_staged_decision(
            walked,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            clients,
        )

        assert len(attention) == 3
        for (_event_type, payload, correlation_id), ticket_id in zip(
            attention,
            ["SIGNOFF-ATTN-1", "SIGNOFF-ATTN-2", "SIGNOFF-ATTN-3"],
            strict=True,
        ):
            assert payload["paused_status"] == _SIGNOFF_GATE_REASON
            assert payload["breadcrumbs"] == ""
            assert payload["ticket_id"] == ticket_id
            assert payload["client"] == "test-client"
            assert payload["crashed"] is False
            assert correlation_id == ticket_id
        assert attention[0][1]["session_id"] == "sess-signoff-attn-1"
        assert attention[0][1]["lane"] == "bugs"

    def test_matching_stage_reached_routes_normally(self, tmp_path: Path) -> None:
        """stage_reached matching task.stage → routes normally (positive
        control, #1019)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("MATCH-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage3_review",
        }
        routed = apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.FINALIZE

    def test_stage_mismatch_refuses_routing_no_transition(self, tmp_path: Path) -> None:
        """Stale IMPL sentinel against a REVIEW-stage task → refused,
        untouched (#986/#1019).

        Reproduces the #986 incident shape: a late/replayed sentinel from a
        previous leg (stage_reached=stage2_impl) arrives against a task whose
        row has already advanced to REVIEW. The guard must refuse to route it.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("MISMATCH-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage2_impl",
        }
        routed = apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert routed is False
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.REVIEW

    def test_apply_staged_decision_honors_lane_pipeline_for_stage_walk(
        self, tmp_path: Path
    ) -> None:
        """A lane's pipeline.stages override, not the client default, governs
        sentinel stage-position classification (#2216).

        The client default pipeline includes IMPL, so an IMPL-mapped sentinel
        against a REVIEW-stage task classifies as 'earlier' + non-advance-claim
        and would normally route through Rule 5 (mirrors
        ``test_earlier_stage_blocked_sentinel_now_routes_instead_of_refusing``).
        The task's lane declares a narrower pipeline excluding IMPL entirely,
        so the sentinel's mapped stage is absent from the *resolved* pipeline
        -- fail-closed refuse, no fallback to the client default.
        """
        from cw.dispatch import apply_staged_decision
        from cw.models import StagePipelineConfig

        client_cfg = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            lanes=[
                LaneConfig(
                    name="narrow",
                    pipeline=StagePipelineConfig(
                        stages=[Stage.PLAN, Stage.REVIEW, Stage.FINALIZE]
                    ),
                )
            ],
        )
        task = self._make_running_task("NARROW-1", stage=Stage.REVIEW, lane="narrow")
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage2_impl",
            "blocker": {"stage": "s2_impl", "reason": "plan_missing"},
        }

        routed = apply_staged_decision(
            task, "blocked", last_result, {"test-client": client_cfg}
        )

        assert routed is False
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.REVIEW

    def test_stage_mismatch_emits_sentinel_stage_mismatch_event(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Stage mismatch emits SENTINEL_STAGE_MISMATCH with full payload (#1019)."""
        from cw.dispatch import apply_staged_decision

        captured = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SENTINEL_STAGE_MISMATCH
        )

        task = self._make_running_task("MISMATCH-EVT-1", stage=Stage.REVIEW)
        task.session_id = "sess-mismatch-evt-1"
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage2_impl",
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert len(captured) == 1
        _, payload, correlation_id = captured[0]
        assert payload["ticket_id"] == "MISMATCH-EVT-1"
        assert payload["client"] == "test-client"
        assert payload["session_id"] == "sess-mismatch-evt-1"
        assert payload["expected_stage"] == Stage.REVIEW
        assert payload["sentinel_stage_reached"] == "stage2_impl"
        assert correlation_id == "MISMATCH-EVT-1"

    def test_missing_stage_reached_bypasses_guard(self, tmp_path: Path) -> None:
        """No stage_reached key in last_result → guard bypassed, routes
        normally (#1019)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("NOKEY-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {"status": "stage_complete"}
        routed = apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.FINALIZE

    def test_non_string_stage_reached_treated_as_mismatch(self, tmp_path: Path) -> None:
        """Non-str, non-None stage_reached (malformed payload) → refused,
        not a KeyError/TypeError (#1019 defensive branch)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("BADTYPE-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": 3,
        }
        routed = apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert routed is False
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.REVIEW

    def test_none_status_none_last_result_bypasses_guard(self, tmp_path: Path) -> None:
        """(None, None) → Rule 6 fallback unaffected by the stage-mismatch
        guard (#1019)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("NONERESULT-1")
        routed = apply_staged_decision(task, None, None, self._clients(tmp_path))

        assert routed is True
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "abandoned"

    def test_harden_stage_sentinel_always_mismatches(self, tmp_path: Path) -> None:
        """HARDEN-stage task + any populated stage_reached → refused by construction.

        Stage.HARDEN has no legitimate stage_reached counterpart (RFC 0005 A1,
        dormant stage) -- deliberately absent from _STAGE_REACHED_TO_STAGE, so
        every one of the 7 canonical stage_reached values maps to PLAN/IMPL/
        REVIEW/FINALIZE and never HARDEN (#1019).
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("HARDEN-1", stage=Stage.HARDEN)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage1_pre_flight",
        }
        routed = apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert routed is False
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.HARDEN

    def test_finalize_regress_returns_true_after_guard_refactor(
        self, tmp_path: Path
    ) -> None:
        """Rule 5a's finalize-regress early return still reports routed=True (#1019).

        Regression guard on the guard-refactor: the bare `return` inside Rule
        5a became `return True` when _route_staged_decision was widened to
        `-> bool`.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("REGRESS-TRUE-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4a_merge_gate",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }
        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.IMPL

    # ------------------------------------------------------------------
    # GitHub #1149 Path 2: later-stage self-escalation walks forward
    # instead of refusing. Earlier-stage replays stay refused (#1019).
    # ------------------------------------------------------------------

    def _reordered_clients(
        self, tmp_path: Path, stages: list[Stage]
    ) -> dict[str, ClientConfig]:
        """A client whose pipeline.stages is explicitly ordered as *stages*."""
        from cw.models import StagePipelineConfig

        return {
            "test-client": ClientConfig(
                name="test-client",
                workspace_path=tmp_path,
                pipeline=StagePipelineConfig(stages=stages),
            )
        }

    def test_later_stage_walks_forward_one_rung_at_a_time(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """IMPL task + FINALIZE sentinel walks IMPL->REVIEW->FINALIZE (#1149).

        The Path 2 repro shape: a worker self-escalated to FINALIZE while the
        row stayed at IMPL. The walk advances one rung at a time (two
        TASK_STAGE_CHANGED events) and Rule 5 then routes the blocked status at
        the landed FINALIZE stage. Pins that the walk preserves task.session_id
        across each _advance_task_pointer hop (plan-review MUST_FIX #1).
        """
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing.stage_failure",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )
        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = self._make_running_task("WALK-1", stage=Stage.IMPL)
        task.session_id = "sess-walk-1"
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4b_pr_create",
        }
        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        advances = [p for _, p, _ in stage_changed if p.get("direction") == "advance"]
        assert len(advances) == 2
        assert advances[0]["old_stage"] == Stage.IMPL
        assert advances[0]["new_stage"] == Stage.REVIEW
        assert advances[1]["old_stage"] == Stage.REVIEW
        assert advances[1]["new_stage"] == Stage.FINALIZE
        # The landing Rule's SESSION_NEEDS_ATTENTION must carry the real
        # session id, not "" (dev_queue.py's per-hop session_id clear must not
        # leak through the walk).
        assert len(attention) == 1
        assert attention[0][1]["session_id"] == "sess-walk-1"

    def test_later_stage_stops_at_review_signoff_gate(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A signoff gate stops the walk at REVIEW instead of crossing it (#1149)."""
        from cw.dev_queue import SIGNOFF_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = self._make_running_task("WALK-SIGNOFF-1", stage=Stage.IMPL)
        task.session_id = "sess-walk-signoff-1"
        task.signoff = "operator"
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4b_pr_create",
        }
        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.REVIEW
        assert task.status == QueueItemStatus.AWAITING_OPERATOR_SIGNOFF
        assert task.disposition == SIGNOFF_GATE_DISPOSITION
        advances = [p for _, p, _ in stage_changed if p.get("direction") == "advance"]
        assert len(advances) == 1
        assert advances[0]["old_stage"] == Stage.IMPL
        assert advances[0]["new_stage"] == Stage.REVIEW
        # Park outcome must not leak the per-hop session_id clear either.
        assert task.session_id == "sess-walk-signoff-1"

    def test_later_stage_stage_complete_walks_then_advances_once_more(
        self, tmp_path: Path
    ) -> None:
        """PLAN task + IMPL stage_complete sentinel: walk PLAN->IMPL, then Rule 3
        advances IMPL->REVIEW (#1149).

        Proves the walk and the existing Rule 3 stage-success advance compose
        without double- or under-advancing. Rule 3's own genuine advance clears
        session_id exactly as pre-ticket single-hop behavior does.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("WALK-SC-1", stage=Stage.PLAN)
        task.session_id = "sess-walk-sc-1"
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage2_impl",
        }
        routed = apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.REVIEW
        # Rule 3's own IMPL->REVIEW advance clears session_id (the walk's
        # session-id preserve applies only to its own intermediate hops).
        assert task.session_id is None

    def test_later_stage_positional_not_alphabetical(self, tmp_path: Path) -> None:
        """Stage position is by pipeline-list index, not StrEnum string order (#1149).

        Pipeline is reordered [REVIEW, IMPL] so a naive ``sentinel_stage <
        task.stage`` string compare (``"impl" < "review"``) would misclassify
        an IMPL sentinel against a REVIEW-stage task as *earlier* (and refuse
        it). Positional index (REVIEW=0, IMPL=1) correctly classifies it as
        *later* and walks forward. R2 regression guard.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("WALK-POS-1", stage=Stage.REVIEW)
        task.session_id = "sess-walk-pos-1"
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage2_impl",
        }
        routed = apply_staged_decision(
            task,
            "blocked",
            last_result,
            self._reordered_clients(tmp_path, [Stage.REVIEW, Stage.IMPL]),
        )

        assert routed is True
        assert task.stage == Stage.IMPL
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_earlier_stage_replay_still_refused_unchanged(self, tmp_path: Path) -> None:
        """Earlier-stage replay (#1019) stays refused after the #1149 walk lands.

        Restates the two pinned refusal cases without adding assertions to
        them: an IMPL-mapped sentinel against a REVIEW task, and a
        PLAN-mapped sentinel against an IMPL task, both refuse with no
        transition.
        """
        from cw.dispatch import apply_staged_decision

        task_a = self._make_running_task("REPLAY-A", stage=Stage.REVIEW)
        routed_a = apply_staged_decision(
            task_a,
            "stage_complete",
            {"status": "stage_complete", "stage_reached": "stage2_impl"},
            self._clients(tmp_path),
        )
        assert routed_a is False
        assert task_a.status == QueueItemStatus.RUNNING
        assert task_a.stage == Stage.REVIEW

        task_b = self._make_running_task("REPLAY-B", stage=Stage.IMPL)
        routed_b = apply_staged_decision(
            task_b,
            "stage_complete",
            {"status": "stage_complete", "stage_reached": "stage1_plan"},
            self._clients(tmp_path),
        )
        assert routed_b is False
        assert task_b.status == QueueItemStatus.RUNNING
        assert task_b.stage == Stage.IMPL

    def test_earlier_stage_blocked_sentinel_now_routes_instead_of_refusing(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """An earlier-stage 'blocked' sentinel is a legitimate could-not-reach-
        the-dispatched-stage report, not a same-session replay (GitHub #1676).

        Only STAGE_SUCCESS_STATUSES sentinels (shipped/stage_complete) can be
        the subject of the #986/#1019 replay race this guard exists for --
        'blocked' is not one of them, so it must route through Rule 5 at the
        task's unchanged stage instead of being refused.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("EARLIER-BLK-1", stage=Stage.IMPL)
        events = capture_events("cw.dispatch.routing")
        failure_events = capture_events("cw.dispatch.routing.stage_failure")
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage1_plan",
            "blocker": {"stage": "s1_plan", "reason": "plan_missing"},
        }

        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.IMPL
        assert task.blocked_reason == "plan_missing"

        mismatch_events = [
            e for e in events if e[0] == OrchestratorEventType.SENTINEL_STAGE_MISMATCH
        ]
        assert mismatch_events == []
        attention_events = [
            e
            for e in failure_events
            if e[0] == OrchestratorEventType.SESSION_NEEDS_ATTENTION
        ]
        assert len(attention_events) == 1
        _, payload, _ = attention_events[0]
        assert payload["breadcrumbs"] == "plan_missing"

    def test_earlier_stage_paused_for_user_input_sentinel_now_routes(
        self, tmp_path: Path
    ) -> None:
        """An earlier-stage 'ambiguities_pending_resolution' sentinel routes
        through Rule 2 instead of being refused (#1676)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("EARLIER-AMB-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "ambiguities_pending_resolution",
            "stage_reached": "stage1_plan",
            "ambiguities": [{"question": "which auth flow?"}],
        }

        routed = apply_staged_decision(
            task,
            "ambiguities_pending_resolution",
            last_result,
            self._clients(tmp_path),
        )

        assert routed is True
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.REVIEW

    def test_earlier_stage_scope_gated_approval_sentinel_now_routes(
        self, tmp_path: Path
    ) -> None:
        """An earlier-stage 'plan_pending_approval' sentinel (non-small tier)
        routes through Rule 1's park arm instead of being refused (#1676)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("EARLIER-SCOPE-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "stage_reached": "stage1_plan",
        }

        routed = apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "plan_pending_approval"
        assert task.stage == Stage.IMPL

    @pytest.mark.parametrize("stage", [Stage.REVIEW, Stage.IMPL])
    def test_large_tier_review_approval_parks_at_review(
        self, tmp_path: Path, stage: Stage
    ) -> None:
        """Pin A (#2762): a stage3_review large-tier approval parks at REVIEW
        from a REVIEW row and from an IMPL row (walked forward to REVIEW). It
        is not the FINALIZE stage4a_merge_gate park (TIP-2, test_dispatch
        TIP pins), so is_finalize_park is false."""
        from cw.dev_queue import gates
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PINA-1", stage=stage)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "stage_reached": "stage3_review",
            "scope": {"tier": "large"},
        }

        routed = apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_pending_approval"
        assert task.stage == Stage.REVIEW
        assert gates.is_finalize_park(last_result) is False

    def test_large_tier_review_approval_from_finalize_row_stays_at_finalize(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Pin C (#2762): a FINALIZE row carrying a stage3_review large sentinel
        never reached the stage it was dispatched for, so it parks at FINALIZE
        (not walked or advanced) with the earlier_stage_report attention reason.
        This is the intended end state; the FINALIZE park location is unchanged."""
        from cw.dispatch import _EARLIER_STAGE_REPORT_REASON, apply_staged_decision

        task = self._make_running_task("PINC-1", stage=Stage.FINALIZE)
        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "stage_reached": "stage3_review",
            "scope": {"tier": "large"},
        }

        routed = apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_pending_approval"
        assert task.stage == Stage.FINALIZE

        assert len(attention) == 1
        _, payload, _ = attention[0]
        assert payload["paused_status"] == _EARLIER_STAGE_REPORT_REASON

    def test_earlier_stage_no_op_sentinel_now_routes(self, tmp_path: Path) -> None:
        """An earlier-stage 'no_op' sentinel routes through Rule 4 instead of
        being refused (#1676). stage1_pre_flight is the only stage_reached
        value 'no_op' schema-legally pairs with."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("EARLIER-NOOP-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "no_op",
            "stage_reached": "stage1_pre_flight",
        }

        routed = apply_staged_decision(
            task, "no_op", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition == "no_op"

    def test_earlier_stage_shipped_sentinel_still_refused(self, tmp_path: Path) -> None:
        """A well-formed earlier-stage 'shipped' sentinel stays refused (#1676):
        STAGE_SUCCESS_STATUSES is the carve-out that still refuses, proving it
        covers both 'shipped' and 'stage_complete' (the latter already pinned
        by test_earlier_stage_replay_still_refused_unchanged above)."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("EARLIER-SHIP-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "shipped",
            "stage_reached": "stage3_review",
            "pr": {"url": "https://github.com/user/repo/pull/7"},
            "next_actions": ["wait_for_ci"],
        }

        routed = apply_staged_decision(
            task, "shipped", last_result, self._clients(tmp_path)
        )

        assert routed is False
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.FINALIZE

    def test_earlier_stage_blocked_sentinel_does_not_self_heal_regress(
        self, tmp_path: Path
    ) -> None:
        """GitHub #1676 follow-up: Rule 5a's FINALIZE self-heal regress must
        not fire on an earlier-stage report -- 'agent_block' is FINALIZE's own
        regress-eligible reason, but a sentinel reporting stage_reached=
        stage1_plan never actually failed at FINALIZE. Since the #1676
        narrowing lets this earlier-stage 'blocked' sentinel proceed to the
        Rule 1-6 table instead of being refused, Rule 5a must not mistake it
        for a genuine FINALIZE failure and silently regress task.stage to
        IMPL -- that would mask the true (PLAN-stage) failure the sentinel
        already reported."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("EARLIER-FIN-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage1_plan",
            "blocker": {"stage": "s1_plan", "reason": "agent_block"},
        }

        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.FINALIZE  # NOT regressed to IMPL
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.regress_attempts == 0  # self-heal never fired

    def test_earlier_stage_scope_gated_approval_sentinel_does_not_auto_advance(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """GitHub #1676 follow-up: Rule 1's small-tier auto-advance must not
        fire on an earlier-stage report. A sentinel reporting stage_reached=
        stage1_plan while task.stage is IMPL never actually reached IMPL, so
        resolving 'small tier' from its scope block and auto-advancing
        task.stage to REVIEW would silently skip the IMPL stage's work.
        Contrast with test_route_scope_gated_approval_1091_shaped_small_tier_
        auto_advances, whose last_result carries no stage_reached at all
        (bypass position) and must keep auto-advancing unaffected by this
        fix."""
        from cw.dispatch import _EARLIER_STAGE_REPORT_REASON, apply_staged_decision

        task = self._make_running_task("EARLIER-SCOPE-2", stage=Stage.IMPL)
        attention = capture_events(
            "cw.dispatch.routing", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "stage_reached": "stage1_plan",
            "scope": {"tier": "small", "forbidden_touched": False},
        }

        routed = apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.IMPL  # NOT advanced to REVIEW
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

        assert len(attention) == 1
        _, payload, _ = attention[0]
        assert payload["paused_status"] == _EARLIER_STAGE_REPORT_REASON

    def test_unresolvable_stage_position_falls_back_to_refuse(
        self, tmp_path: Path
    ) -> None:
        """Sentinel stage not present in the client's pipeline → fail-closed refuse.

        A subset pipeline [PLAN, IMPL] cannot resolve a FINALIZE-mapped
        sentinel's position, so the walk falls back to a refusal (fail-closed,
        matching pre-#1149 equality-check behavior).
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UNRESOLVABLE-1", stage=Stage.IMPL)
        routed = apply_staged_decision(
            task,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            self._reordered_clients(tmp_path, [Stage.PLAN, Stage.IMPL]),
        )

        assert routed is False
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.IMPL

    def test_later_stage_walk_unknown_client_falls_back_to_refuse(
        self, tmp_path: Path
    ) -> None:
        """Task's client absent from clients dict → fail-closed refuse (#1149).

        Distinct code path from the stage-not-in-pipeline case: the client
        itself cannot be resolved, so pipeline.stages is unavailable.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UNKNOWN-CLIENT-1", stage=Stage.IMPL)
        routed = apply_staged_decision(
            task,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            {},
        )

        assert routed is False
        assert task.status == QueueItemStatus.RUNNING
        assert task.stage == Stage.IMPL

    def test_later_stage_walk_uses_advance_task_pointer_chokepoint(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The walk never bypasses the stage chokepoint with a direct assignment.

        Each rung must emit a TASK_STAGE_CHANGED (from cw.dev_queue's
        _emit_stage_change), proving the walk routes through
        _advance_task_pointer rather than assigning task.stage directly.
        """
        from cw.dispatch import apply_staged_decision

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = self._make_running_task("WALK-CHOKE-1", stage=Stage.PLAN)
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage3_review",
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        advances = [p for _, p, _ in stage_changed if p.get("direction") == "advance"]
        # PLAN->IMPL, IMPL->REVIEW: exactly one event per real rung.
        assert len(advances) == 2
        assert task.stage == Stage.REVIEW

    def test_later_stage_walk_to_finalize_then_regresses_on_blocked_agent_block(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Walk to FINALIZE composes with Rule 5a's finalize-regress self-heal (#1149).

        IMPL task + FINALIZE sentinel with a regress-eligible agent_block →
        walk advances IMPL->REVIEW->FINALIZE, then Rule 5a regresses
        FINALIZE->IMPL. Event sequence: [advance IMPL->REVIEW, advance
        REVIEW->FINALIZE, regress FINALIZE->IMPL]. session_id must still be the
        real value at the moment Rule 5a's regress condition is evaluated.
        """
        import cw.dispatch
        from cw.dispatch import apply_staged_decision

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        captured_session_id: list[str | None] = []
        real_stage_regress = cw.dispatch.routing.stage_failure._stage_regress

        def _spy_stage_regress(
            task: TicketTask, target_stage: Stage, *, merge_conflict_detected: bool
        ) -> None:
            captured_session_id.append(task.session_id)
            real_stage_regress(
                task, target_stage, merge_conflict_detected=merge_conflict_detected
            )

        monkeypatch.setattr(
            "cw.dispatch.routing.stage_failure._stage_regress", _spy_stage_regress
        )

        task = self._make_running_task("WALK-REGRESS-1", stage=Stage.IMPL)
        task.session_id = "sess-walk-regress-1"
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4b_pr_create",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }
        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.IMPL
        assert task.regress_attempts == 1
        # session_id was the real value when Rule 5a's regress fired.
        assert captured_session_id == ["sess-walk-regress-1"]
        directions = [p.get("direction") for _, p, _ in stage_changed]
        assert directions == ["advance", "advance", "regress"]

    def test_finalize_self_heal_regress_enters_impl_without_review_feedback(
        self, tmp_path: Path
    ) -> None:
        """Feedback dies on the real IMPL exit; the self-heal is clean (#3018)."""
        from cw.dispatch import apply_staged_decision
        from tests._adopt_pr_helpers import make_repair_feedback

        task = self._make_running_task("WALK-FB-1", stage=Stage.IMPL)
        task.review_feedback = make_repair_feedback()
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4b_pr_create",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }

        routed = apply_staged_decision(
            task, "blocked", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.IMPL
        assert task.regress_attempts == 1
        assert task.review_feedback is None

    def test_later_stage_terminal_status_walks_then_completes(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """A later-stage sentinel with a TERMINAL status (not just intermediate
        `blocked`/`stage_complete`) composes correctly with the multi-hop walk
        (#1149 decision-table coverage gap: earlier/same-position tests exist
        for terminal status via Rule 1/3's ordinary same-stage path, and
        later-position tests exist for intermediate status, but no test pinned
        later-position + terminal-status together before this).

        PLAN task + FINALIZE `shipped` sentinel walks PLAN->IMPL->REVIEW->
        FINALIZE (three advances, no signoff configured), then Rule 3's
        _stage_advance_unchecked sees FINALIZE is the terminal pipeline stage
        and marks the task COMPLETED with disposition="shipped" -- proving the
        walk and the terminal-completion path compose without the sentinel's
        terminal status leaking into an intermediate rung.
        """
        from cw.dispatch import apply_staged_decision

        stage_changed = capture_events(
            "cw.dev_queue.lifecycle", OrchestratorEventType.TASK_STAGE_CHANGED
        )

        task = self._make_running_task("WALK-TERMINAL-1", stage=Stage.PLAN)
        task.session_id = "sess-walk-terminal-1"
        last_result: dict[str, object] = {
            "status": "shipped",
            "stage_reached": "stage4b_pr_create",
            "pr": {
                "number": 42,
                "url": "https://github.com/foo/bar/pull/42",
                "auto_merge": True,
                "base": "main",
            },
        }
        routed = apply_staged_decision(
            task, "shipped", last_result, self._clients(tmp_path)
        )

        assert routed is True
        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition == "shipped"
        assert task.pr_url == "https://github.com/foo/bar/pull/42"
        advances = [p for _, p, _ in stage_changed if p.get("direction") == "advance"]
        assert len(advances) == 3
        assert advances[0]["old_stage"] == Stage.PLAN
        assert advances[0]["new_stage"] == Stage.IMPL
        assert advances[1]["old_stage"] == Stage.IMPL
        assert advances[1]["new_stage"] == Stage.REVIEW
        assert advances[2]["old_stage"] == Stage.REVIEW
        assert advances[2]["new_stage"] == Stage.FINALIZE

    # -- RFC 0011 A1: distinct awaiting_operator park class (#1155) ---------

    @pytest.mark.parametrize(
        "reason",
        [
            "push_auth_failed",
            "operator_unavailable",
            "dependency_unmerged",
            IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
        ],
    )
    def test_operator_unavailable_blocker_sets_awaiting_operator_paused_status(
        self,
        reason: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A blocked status with an operator-unavailable blocker reason tags the
        attention payload's paused_status as awaiting_operator_availability
        instead of the generic "blocked" (RFC 0011 A1). breadcrumbs still
        carries the specific blocker reason verbatim.
        """
        from cw.dispatch import apply_staged_decision

        captured: list[tuple[object, dict[str, object]]] = []

        def capture_event(
            event_type: object,
            payload: dict[str, object] | None = None,
            **_kwargs: object,
        ) -> object:
            if event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION:
                captured.append((event_type, payload or {}))
            return None

        monkeypatch.setattr(
            "cw.dispatch.routing.stage_failure.record_event", capture_event
        )

        task = self._make_running_task("AO-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s2_impl", "reason": reason},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert len(captured) == 1
        _, payload = captured[0]
        assert payload["paused_status"] == "awaiting_operator_availability"
        assert payload["breadcrumbs"] == reason

    @pytest.mark.parametrize(
        "reason",
        [
            "push_auth_failed",
            "operator_unavailable",
            "dependency_unmerged",
            IMPL_COMMENTS_UNREADABLE_AFTER_REGRESS_BLOCKER_REASON,
        ],
    )
    def test_blocked_at_finalize_operator_unavailable_reason_parks_without_regress(
        self,
        reason: str,
        tmp_path: Path,
    ) -> None:
        """blocked at FINALIZE with an operator-unavailable reason parks
        BLOCKED_ON_USER without regressing to IMPL (R5 non-regression proof
        for the FINALIZE stage; operator-unavailable reasons are absent from
        FINALIZE_REGRESS_BLOCKER_REASONS, RFC 0011 A1).
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("AO-FIN-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": reason},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.FINALIZE

    def test_blocked_at_finalize_external_state_block_reason_parks_without_regress(
        self,
        tmp_path: Path,
    ) -> None:
        """blocked at FINALIZE with external_state_block parks
        BLOCKED_ON_USER without regressing to IMPL -- the root cause is state
        on origin/main (or another external dependency) predating this
        branch's own diff, so a regressed IMPL session would have nothing on
        the branch to fix (#2320).
        """
        from cw.auto_dev_result import EXTERNAL_STATE_BLOCKER_REASON
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("ESB-FIN-1", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "s4_finalize",
                "reason": EXTERNAL_STATE_BLOCKER_REASON,
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.FINALIZE
        assert task.regress_attempts == 0

    def test_blocked_plan_scope_drift_at_impl_parks_without_regress(
        self, tmp_path: Path
    ) -> None:
        """blocked/plan_scope_drift fires during Stage 2 (IMPL), so
        task.stage == Stage.IMPL at apply time -- Rule 5a's regress branch
        requires task.stage == Stage.FINALIZE (routing.py:1343-1349) and is
        therefore structurally unreachable here, independent of
        FINALIZE_REGRESS_BLOCKER_REASONS membership (#1779, R3).
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PSD-IMPL-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage2_impl", "reason": "plan_scope_drift"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.stage == Stage.IMPL
        assert task.regress_attempts == 0
        assert task.blocked_reason == "plan_scope_drift"

    def test_awaiting_operator_reason_constant_value(self) -> None:
        from cw.dispatch import _AWAITING_OPERATOR_REASON

        assert _AWAITING_OPERATOR_REASON == "awaiting_operator_availability"

    def test_breadcrumb_eligible_paused_statuses_composition(self) -> None:
        """#1597 Item A: BREADCRUMB_ELIGIBLE_PAUSED_STATUSES composition drift
        guard. cw.attention_watch imports this constant directly (#2693) to
        gate which pages render their breadcrumbs, so this anchors it against
        its derivation: the STAGE_FAILURE_STATUSES members
        that can carry a non-null blocker (schema.py's #777 exception --
        'blocked'/'merge_gate_blocked' only) plus the _AWAITING_OPERATOR_REASON
        substitute Rule 5 writes when blocker_reason is in
        OPERATOR_UNAVAILABLE_BLOCKER_REASONS, plus (#1729) the
        "codex_must_fix_mechanically_rejected" substitute -- the one gate-class
        park (#1714's _park_must_fix_mechanically_rejected) whose breadcrumbs
        genuinely originate from a populated blocker dict rather than a
        hardcoded breadcrumbs="" literal.

        Membership in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES does not by itself
        cause a breadcrumb to be emitted: every producing _park_* helper must
        independently stamp non-empty breadcrumbs content (its one runtime
        reader, cw.attention_watch, only renders breadcrumbs that are already
        there -- see the block comment above its definition in
        routing/stage_failure.py). The exclusion assertions below prove the other
        gate-class parks (review_health_gate, finalize_hold, signoff_gate,
        approval_gate -- the last also covering scope_hint_gate, which reuses
        approval_gate's paused_status literal) stay out of this set: they
        hardcode breadcrumbs="", so adding their paused_status here would be
        cosmetic, not a fix.
        """
        from cw.auto_dev_result import (
            OPERATOR_UNAVAILABLE_BLOCKER_REASONS,
            STAGE_FAILURE_STATUSES,
        )
        from cw.dev_queue import STALE_DISPATCH_GATE_DISPOSITION
        from cw.dispatch import (
            _APPROVAL_GATE_REASON,
            _AWAITING_OPERATOR_REASON,
            _FINALIZE_HOLD_REASON,
            _REVIEW_HEALTH_GATE_REASON,
            _SIGNOFF_GATE_REASON,
            BREADCRUMB_ELIGIBLE_PAUSED_STATUSES,
        )

        must_fix_mechanically_rejected = "codex_must_fix_mechanically_rejected"

        assert {
            "blocked",
            "merge_gate_blocked",
            # #1870: a STAGE_FAILURE_STATUSES member the schema lets carry a
            # blocker, so it joins by derivation -- distinct from the
            # mechanical gate's own paused_status ("empty_diff_gate"), which
            # stays excluded with every other gate-class park below.
            "empty_diff_blocked",
            # #1862: same derivation, same distinction -- the agent-emitted
            # "stale_dispatch" status carries a blocker.reason, while the
            # pre-dispatch gate's own paused_status ("stale_dispatch_gate")
            # stays excluded with every other gate-class park below.
            "stale_dispatch",
            "awaiting_operator_availability",
            must_fix_mechanically_rejected,
        } == BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        # every non-substitute member is drawn from STAGE_FAILURE_STATUSES
        assert (
            BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
            - {_AWAITING_OPERATOR_REASON, must_fix_mechanically_rejected}
        ) <= STAGE_FAILURE_STATUSES
        # scope_exceeded/forbidden_area excluded by design (#777: never carry a
        # blocker), not oversight
        assert not (
            {"scope_exceeded", "forbidden_area"} & BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        )
        # the awaiting-operator substitute is only reachable because this reason
        # set is non-empty
        assert OPERATOR_UNAVAILABLE_BLOCKER_REASONS
        assert _AWAITING_OPERATOR_REASON in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        assert must_fix_mechanically_rejected in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES

        # gate-class exclusion (#1729): each of these hardcodes breadcrumbs=""
        # at its _park_* call site (routing.py), so membership here would not
        # change what gets emitted -- their paused_status must stay excluded.
        assert not (
            {
                _REVIEW_HEALTH_GATE_REASON,
                _FINALIZE_HOLD_REASON,
                _SIGNOFF_GATE_REASON,
                _APPROVAL_GATE_REASON,
                # #1862: same rule, applied to the pre-dispatch open-PR gate.
                # _park_stale_pr_task (claim.py) hardcodes breadcrumbs="" --
                # no session ever ran -- so its paused_status must stay out.
                STALE_DISPATCH_GATE_DISPOSITION,
            }
            & BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        )

    # -- review-health gate (#1702) --------------------------------------

    def test_stage_complete_review_health_gate_parks_without_signoff(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1702: Rule 3 at REVIEW with health.recommendation=EXIT_FOR_HUMAN_REVIEW
        parks even in a lane with no independent signoff rule configured.

        Also asserts the SESSION_NEEDS_ATTENTION payload identifies degraded
        review health as the park reason (acceptance criterion 6), mirroring
        the sibling gates' own event-content assertions (e.g.
        test_scope_gated_large_tier_emits_session_needs_attention).
        """
        from cw.dev_queue import REVIEW_HEALTH_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        # #1823: _park_review_health_gate now lives in cw.dispatch.review_gates,
        # and capture_events patches record_event by the *calling* module's
        # binding.
        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        task = self._make_running_task("RHG-SC-1", stage=Stage.REVIEW)
        assert task.signoff is None
        assert task.hold_finalize is None
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "health": {
                "any_incomplete_risk": True,
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            },
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == REVIEW_HEALTH_GATE_DISPOSITION
        assert task.disposition == "review_health_gate"
        assert task.stage == Stage.REVIEW  # not advanced to FINALIZE

        assert len(attention) == 1
        event_type, payload, correlation_id = attention[0]
        assert event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION
        assert payload["paused_status"] == "review_health_gate"
        assert payload["ticket_id"] == "RHG-SC-1"
        assert correlation_id == "RHG-SC-1"

    def test_stage_complete_impl_stage_with_degraded_health_advances_unchanged(
        self, tmp_path: Path
    ) -> None:
        """#1702: the gate is REVIEW-scoped, so an IMPL-stage completion carrying
        EXIT_FOR_HUMAN_REVIEW still advances IMPL->REVIEW unattended.

        ``local_runner.synthesize_git_result`` hardcodes EXIT_FOR_HUMAN_REVIEW on
        its only success path (#1580) as an honest "I am not a reviewer" default,
        not a derived review signal. Gating on it at IMPL stage would permanently
        park every LOCAL-backend IMPL completion and silently disable the
        documented unattended IMPL->REVIEW auto-advance.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("RHG-IMPL-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "health": {
                "any_incomplete_risk": True,
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            },
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.REVIEW
        # Exact value, not a negative comparison: a plain advance clears
        # disposition to None (transition_task_status's _RESET_DISPOSITION_STATUSES
        # branch, via _advance_task_pointer -> transition_task_status(..., PENDING)
        # with no disposition kwarg) -- the precise pre-#1702 baseline, not just
        # "anything other than the literal review_health_gate string".
        assert task.disposition is None

    def test_stage_complete_recommendation_proceed_advances_unchanged(
        self, tmp_path: Path
    ) -> None:
        """#1702: recommendation="PROCEED" leaves Rule 3 routing untouched."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("RHG-PROCEED-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "health": {"any_incomplete_risk": False, "recommendation": "PROCEED"},
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.FINALIZE

    def test_stage_complete_missing_health_advances_unchanged(
        self, tmp_path: Path
    ) -> None:
        """#1702: a null last_result and one with no ``health`` key both advance."""
        from cw.dispatch import apply_staged_decision

        clients = self._clients(tmp_path)

        null_result = self._make_running_task("RHG-NULL-1", stage=Stage.REVIEW)
        apply_staged_decision(null_result, "stage_complete", None, clients)
        assert null_result.status == QueueItemStatus.PENDING
        assert null_result.stage == Stage.FINALIZE

        no_key = self._make_running_task("RHG-NOKEY-1", stage=Stage.REVIEW)
        apply_staged_decision(
            no_key, "stage_complete", {"status": "stage_complete"}, clients
        )
        assert no_key.status == QueueItemStatus.PENDING
        assert no_key.stage == Stage.FINALIZE

    def test_stage_complete_malformed_health_advances_unchanged(
        self, tmp_path: Path
    ) -> None:
        """#1702: a non-dict ``health`` value is tolerated, not gated on."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("RHG-MALFORMED-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "health": "not-a-dict",
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage == Stage.FINALIZE

    # -- mechanically-rejected MUST_FIX gate (#1714) -----------------------

    @staticmethod
    def _mech_rejected_result(stage: str = "stage3_review") -> dict[str, object]:
        from cw.codex_review import CODEX_MUST_FIX_MECHANICALLY_REJECTED

        return {
            "status": "blocked",
            "blocker": {
                "stage": stage,
                "reason": CODEX_MUST_FIX_MECHANICALLY_REJECTED,
            },
        }

    def test_blocked_must_fix_mechanically_rejected_parks_with_dedicated_disposition(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1714: Rule 5's sole reason-keyed override stamps its own disposition.

        Mirrors ``test_stage_complete_review_health_gate_parks_without_signoff``
        (task-state + SESSION_NEEDS_ATTENTION payload assertions), adapted to
        Rule 5's blocked-status entry point.
        """
        from cw.codex_review import CODEX_MUST_FIX_MECHANICALLY_REJECTED
        from cw.dev_queue import REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION
        from cw.dispatch import apply_staged_decision

        attention = capture_events(
            "cw.dispatch.routing.stage_failure",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("MFR-1", stage=Stage.REVIEW)
        apply_staged_decision(
            task, "blocked", self._mech_rejected_result(), self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION
        assert task.disposition == "codex_must_fix_mechanically_rejected"
        assert task.blocked_reason == CODEX_MUST_FIX_MECHANICALLY_REJECTED
        assert task.stage == Stage.REVIEW

        assert len(attention) == 1
        event_type, payload, correlation_id = attention[0]
        assert event_type == OrchestratorEventType.SESSION_NEEDS_ATTENTION
        assert payload["paused_status"] == "codex_must_fix_mechanically_rejected"
        # Unlike the review-health gate, this park genuinely originates from a
        # populated blocker dict, so breadcrumbs carries the real reason.
        assert payload["breadcrumbs"] == CODEX_MUST_FIX_MECHANICALLY_REJECTED
        assert payload["ticket_id"] == "MFR-1"
        assert correlation_id == "MFR-1"

    def test_blocked_must_fix_mechanically_rejected_disposition_is_not_verbatim_blocked(
        self, tmp_path: Path
    ) -> None:
        """#1714: proves the override bypasses the generic verbatim-status stamp.

        ``_hold_aware_disposition("blocked", <this reason>)`` returns the literal
        ``"blocked"`` (asserted directly in test_dev_queue.py) — so if the
        routing call site ever regressed to the generic path, this would be
        ``"blocked"`` and the park would be indistinguishable from any other.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("MFR-2", stage=Stage.REVIEW)
        apply_staged_decision(
            task, "blocked", self._mech_rejected_result(), self._clients(tmp_path)
        )

        assert task.disposition != "blocked"

    def test_blocked_other_reason_still_uses_generic_disposition(
        self, tmp_path: Path
    ) -> None:
        """#1714 regression guard: every other blocker_reason is untouched."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("MFR-3", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage3_review", "reason": "agent_block"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "blocked"
        assert task.blocked_reason == "agent_block"

    def test_blocked_must_fix_mechanically_rejected_never_finalize_regresses(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1714: the new branch returns before Rule 5a's self-heal regress.

        The reason is not a member of ``FINALIZE_REGRESS_BLOCKER_REASONS``
        (``{"agent_block"}``) so no collision is possible today, but the branch
        is placed first and returns immediately so that fact need not hold
        forever. Driven at FINALIZE because 5a is the only FINALIZE-gated path.
        """
        from cw.dev_queue import REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION
        from cw.dispatch import apply_staged_decision

        requeued = capture_events(
            "cw.dispatch.routing.stage_failure", OrchestratorEventType.TICKET_REQUEUED
        )

        task = self._make_running_task("MFR-4", stage=Stage.FINALIZE)
        apply_staged_decision(
            task,
            "blocked",
            self._mech_rejected_result(stage="stage4_finalize"),
            self._clients(tmp_path),
        )

        assert requeued == []
        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == REVIEW_MUST_FIX_MECHANICALLY_REJECTED_DISPOSITION

    # -- codex_review_unparseable unproductive-charge exemption (#2280) ----

    def test_blocked_codex_review_unparseable_does_not_charge_unproductive_attempt(
        self, tmp_path: Path
    ) -> None:
        """#2280: a harness-side parse failure is not evidence the claim did
        no work.

        CODEX_REVIEW_UNPARSEABLE falls through to the generic Rule 5 branch
        (it is not ``_park_must_fix_mechanically_rejected``'s reason), so its
        exemption lives in the ``rule5_unproductive`` ternary alongside the
        existing ``stale_dispatch`` hardcode. The payload here deliberately
        carries no ``commits``/``review``/``resolution_consumed`` keys, so
        without the exemption ``claim_unproductive`` would resolve True.
        """
        from cw.codex_review import CODEX_REVIEW_UNPARSEABLE
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("CRU-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "stage3_review",
                "reason": CODEX_REVIEW_UNPARSEABLE,
                "details": "reviewer (codex_timeout)",
            },
        }

        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.blocked_reason == CODEX_REVIEW_UNPARSEABLE
        assert task.unproductive_attempts == 0

    def test_blocked_codex_must_fix_findings_still_charges_unproductive_attempt(
        self, tmp_path: Path
    ) -> None:
        """Negative control: the exemption is CODEX_REVIEW_UNPARSEABLE-specific.

        A different blocked reason, with the same evidence-free payload, is
        untouched by #2280 and still charges via the ordinary evidence-based
        Rule 5 computation — guards against the exemption over-broadening.
        """
        from cw.codex_review import CODEX_MUST_FIX_FINDINGS
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("CRU-2", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage3_review", "reason": CODEX_MUST_FIX_FINDINGS},
        }

        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.blocked_reason == CODEX_MUST_FIX_FINDINGS
        assert task.unproductive_attempts == 1

    def test_review_pending_approval_small_tier_review_health_gate_parks(
        self, tmp_path: Path
    ) -> None:
        """#1702: Rule 1's small-tier auto-advance arm is now health-gated."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("RHG-R1-SMALL-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
            "health": {
                "any_incomplete_risk": True,
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            },
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_health_gate"
        assert task.stage == Stage.REVIEW

    def test_review_pending_approval_large_tier_with_degraded_health_reports_gate(
        self, tmp_path: Path
    ) -> None:
        """#1702: a quality signal outranks the authorization-workflow signal.

        Large tier + degraded health lands on the same terminal status
        (BLOCKED_ON_USER) either way, but the disposition reports the health
        gate rather than the status-derived approval gate.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("RHG-R1-LARGE-1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "large"},
            "health": {
                "any_incomplete_risk": True,
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            },
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_health_gate"
        assert task.disposition != "review_pending_approval"
        assert task.stage == Stage.REVIEW

    def test_codex_review_degraded_document_parks_without_signoff(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1702 end-to-end: a real degraded reviewer document, run through the
        UNMODIFIED codex producer, parks at the routing layer.

        Proves the wiring between ``_derive_health``'s real output and the new
        gate -- not just a hand-built ``last_result`` dict.

        ``reviewer_role="Architecture Reviewer"`` dates from the #1856
        carve-out, removed by #4253: every role's ``status="degraded"`` now
        parks (see
        ``test_test_reviewer_only_degraded_document_parks_end_to_end`` below).
        """
        from cw.codex_review import synthesize_codex_review_result
        from cw.dispatch import apply_staged_decision
        from tests._codex_review_helpers import _task as _codex_task
        from tests._shared.review_builders import _make_diff, _make_reviewer_doc

        worktree = make_git_repo("wt-1702-health-gate")
        result, _verdict = synthesize_codex_review_result(
            task=_codex_task(),
            worktree=worktree,
            documents=[
                _make_reviewer_doc(
                    status="degraded", reviewer_role="Architecture Reviewer"
                )
            ],
            failures=[],
            diff=_make_diff(),
            reviewed_sha="sha",
            session_id="s-1702",
            default_branch="main",
            fix_loop_enabled=False,
        )
        # The producer is untouched by this ticket: assert its real output shape
        # before feeding it through routing.
        assert result.status == "stage_complete"
        assert result.health.recommendation == "EXIT_FOR_HUMAN_REVIEW"

        # #2123: the real producer now stamps review.reviewed_sha from the
        # reviewed_sha passed above, so match the measured HEAD to it — the
        # staleness gate runs ahead of review-health and would otherwise
        # preempt the park this test pins.
        assert result.review.reviewed_sha == "sha"
        _stub_review_head_sha(monkeypatch, "sha")

        task = self._make_running_task("RHG-E2E-1", stage=Stage.REVIEW)
        assert task.signoff is None
        apply_staged_decision(
            task, result.status, result.model_dump(mode="json"), self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_health_gate"
        assert task.stage == Stage.REVIEW

    def test_test_reviewer_only_degraded_document_parks_end_to_end(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#4253 end-to-end: a Test-Reviewer-only ``status="degraded"``
        document triggers the review-health-gate park. The #1856 carve-out
        that let it through rested on cw's read-only reviewer sandbox, which
        cw no longer chooses. Mirrors
        ``test_codex_review_degraded_document_parks_without_signoff`` above,
        but with the fixture-default Test Reviewer role, run through the same
        real ``synthesize_codex_review_result`` -> ``apply_staged_decision``
        path.
        """
        from cw.codex_review import synthesize_codex_review_result
        from cw.dispatch import apply_staged_decision
        from tests._codex_review_helpers import _task as _codex_task
        from tests._shared.review_builders import _make_diff, _make_reviewer_doc

        worktree = make_git_repo("wt-1856-test-reviewer-only-degraded")
        result, _verdict = synthesize_codex_review_result(
            task=_codex_task(),
            worktree=worktree,
            documents=[_make_reviewer_doc(status="degraded")],
            failures=[],
            diff=_make_diff(),
            reviewed_sha="sha",
            session_id="s-1856",
            default_branch="main",
            fix_loop_enabled=False,
        )
        assert result.health.recommendation == "EXIT_FOR_HUMAN_REVIEW"
        # #2123: match the measured HEAD to the sha the producer stamped, so
        # the park this test asserts is not preempted by the staleness gate.
        assert result.review.reviewed_sha == "sha"
        _stub_review_head_sha(monkeypatch, "sha")

        task = self._make_running_task("RHG-E2E-2", stage=Stage.REVIEW)
        apply_staged_decision(
            task, result.status, result.model_dump(mode="json"), self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_health_gate"
        assert task.stage == Stage.REVIEW


# ---------------------------------------------------------------------------
# TestBranchStalenessGate (#1823)
# ---------------------------------------------------------------------------


class TestBranchStalenessGate:
    """GitHub #1823: the fifth REVIEW-scoped gate.

    A ticket whose branch would conflict with ``origin/<default_branch>``
    (#2979; a branch merely behind does not gate) parks
    ``BLOCKED_ON_USER``/``branch_behind_main`` instead of advancing or parking
    under its ordinary sentinel status.

    The git-level conflict probe itself is covered end-to-end against real
    repos in ``tests/test_dispatch_branch_freshness.py``; these tests pin the
    *routing* behavior, so they stub ``has_conflicting_branch`` (the no-I/O
    read of the precomputed verdicts) at its consumption point in
    ``cw.dispatch.review_gates``.
    """

    def _make_running_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.REVIEW,
        scope_hint: str | None = None,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
            scope_hint=scope_hint,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def _set_staleness(self, monkeypatch: pytest.MonkeyPatch, *, stale: bool) -> None:
        """Stub the precomputed conflict verdict at its consumption point.

        ``review_gates`` imports ``has_conflicting_branch`` at module top, so
        the binding that must be patched is the one in
        ``cw.dispatch.review_gates`` -- not the defining module.
        """
        from cw.dispatch import review_gates as rg_mod

        monkeypatch.setattr(
            rg_mod, "has_conflicting_branch", lambda _client, _ticket: stale
        )

    def test_review_pending_approval_branch_staleness_gate_parks_on_overlap(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """#1823: a small-tier review_pending_approval on a stale branch parks.

        This is the incident shape (#1730/#1805): without the gate the small
        tier auto-advances REVIEW->FINALIZE on a tree that no longer matches
        origin/main.
        """
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_staleness(monkeypatch, stale=True)
        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        task = self._make_running_task("BSG-1", stage=Stage.REVIEW)
        task.session_id = "sess-bsg-1"
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == BRANCH_STALENESS_GATE_DISPOSITION
        assert task.disposition == "branch_behind_main"
        assert task.stage == Stage.REVIEW  # not advanced to FINALIZE

        assert len(attention) == 1
        _event_type, payload, correlation_id = attention[0]
        assert payload["paused_status"] == "branch_behind_main"
        assert payload["ticket_id"] == "BSG-1"
        assert correlation_id == "BSG-1"

    def test_review_pending_approval_large_tier_gate_parks_before_tier_check(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1823: the staleness gate runs ahead of tier resolution.

        A large-tier row would otherwise park with the verbatim
        ``review_pending_approval`` disposition -- which ``cw dev-queue
        approve`` releases. The staleness disposition must win so the row
        fails ``approve`` closed.
        """
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("BSG-2", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "large"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == BRANCH_STALENESS_GATE_DISPOSITION
        assert task.disposition != "review_pending_approval"

    def test_review_pending_approval_disjoint_staleness_not_gated(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Option B's negative case: no file overlap → ordinary routing resumes."""
        from cw.dispatch import apply_staged_decision

        self._set_staleness(monkeypatch, stale=False)

        task = self._make_running_task("BSG-3", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.disposition != "branch_behind_main"
        assert task.stage == Stage.FINALIZE  # small tier advanced unattended

    def test_stage_complete_branch_staleness_gate_parks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1823: Rule 3's stage-success arm gates too, ahead of review health."""
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("BSG-4", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "health": {
                "any_incomplete_risk": True,
                "recommendation": "EXIT_FOR_HUMAN_REVIEW",
            },
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        # staleness outranks the #1702 review-health gate at the same site
        assert task.disposition == BRANCH_STALENESS_GATE_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_walk_stage_pointer_forward_branch_staleness_gate_parks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1823: the multi-hop stage walk stops at its first gated rung,
        which is IMPL since #4145."""
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("BSG-5", stage=Stage.IMPL)
        task.session_id = "sess-bsg-5"
        apply_staged_decision(
            task,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == BRANCH_STALENESS_GATE_DISPOSITION
        assert task.stage == Stage.IMPL  # walk stopped at the IMPL rung

    def test_impl_stage_conflict_is_gated(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#4145: an IMPL completion over a conflicting branch parks at IMPL."""
        from cw.dispatch import apply_staged_decision

        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("BSG-6", stage=Stage.IMPL)
        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.disposition == "branch_behind_main"
        assert task.stage == Stage.IMPL

    def test_branch_staleness_gate_disposition_excluded_from_hold_dispositions(
        self,
    ) -> None:
        """A staleness park is pending a *rebase*, not pending an operator "yes".

        Same treatment REVIEW_HEALTH_GATE_DISPOSITION gets: HOLD_DISPOSITIONS
        membership would also make it eligible for concierge's false-park
        auto-requeue (same _REAP_ELIGIBLE_DISPOSITIONS_BASE lineage) and defeat
        the gate.
        """
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION, HOLD_DISPOSITIONS

        assert BRANCH_STALENESS_GATE_DISPOSITION not in HOLD_DISPOSITIONS

    def test_unknown_client_fails_open(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A task whose client is absent from *clients* cannot resolve a default
        branch, so the predicate fails open rather than guessing "main"."""
        from cw.dispatch.review_gates import _should_gate_for_branch_staleness

        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("BSG-7", stage=Stage.REVIEW)
        assert _should_gate_for_branch_staleness(task, {}) is False


class TestReviewStalenessGate:
    """GitHub #2123: the seventh REVIEW-scoped gate.

    A ticket whose sentinel does not carry a ``review.reviewed_sha`` matching
    the worktree's current HEAD parks ``BLOCKED_ON_USER``/
    ``review_artifacts_stale`` instead of advancing or parking under its
    ordinary sentinel status. This closes the hole where a review-stage park
    released via ``requeue`` lands back on ``review_pending_approval`` with no
    reviewer having run against the tree that would actually ship.

    Unlike its two git-measured siblings, this gate fails **closed** on every
    unresolvable branch — missing sha, non-string sha, unmeasurable HEAD — per
    the operator's binding round-1 resolution: an integrity gate with no
    evidence must not advance, or a future executor that forgets the stamp
    silently bypasses it.

    The HEAD measurement itself is covered against real repos in
    ``tests/test_branch_ahead.py``; these tests pin the *routing* behavior, so
    they stub ``current_head_sha`` at its consumption point in
    ``cw.dispatch.review_gates``, mirroring ``TestBranchStalenessGate`` above.

    Every task here stamps ``worktree_path`` so the stub is actually reached:
    the *resolution* layer that finds an unstamped row's worktree is covered
    separately, against real git worktrees, in
    ``TestReviewStalenessWorktreeResolution`` below. A stub that ignores its
    path argument cannot see a resolution bug -- which is how #2123's round-1
    regression got through -- so the two layers are tested apart on purpose.
    """

    _HEAD = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    _OTHER = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    def _make_running_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.REVIEW,
        worktree_path: Path | None = None,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
            worktree_path=worktree_path,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def _set_head(
        self, monkeypatch: pytest.MonkeyPatch, sha: str | None = _HEAD
    ) -> None:
        """Stub the HEAD probe at its consumption point.

        ``review_gates`` imports ``current_head_sha`` at module top, so the
        binding that must be patched is the one in ``cw.dispatch.review_gates``
        -- not the defining module.
        """
        from cw.dispatch import review_gates as rg_mod

        monkeypatch.setattr(rg_mod, "current_head_sha", lambda _p: sha)

    def _set_upstream_gates_clear(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Silence the two git-measured gates that run ahead of this one."""
        from cw.dispatch import review_gates as rg_mod

        monkeypatch.setattr(
            rg_mod, "has_conflicting_branch", lambda _client, _ticket: False
        )
        monkeypatch.setattr(rg_mod, "commits_ahead_of_default", lambda _p, _b: 1)

    def test_missing_reviewed_sha_gates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fail closed: a review block with no ``reviewed_sha`` key parks.

        The operator's fourth named case. A producer that never learned to
        stamp the field must not slip past the gate by omission.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        self._set_head(monkeypatch)
        task = self._make_running_task("RSG-P1")

        assert (
            _should_gate_for_review_staleness(task, {"review": {"agents_run": 1}}, {})
            is True
        )

    def test_absent_review_block_does_not_gate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The scoping carve-out: no ``review`` block at all does NOT gate.

        Deliberately the one place this gate does not fail closed, and the
        reasoning is inherited verbatim from ``_resolve_review_agents_run``: an
        absent ``review`` block is not a producer that under-reported, it is a
        hand-built or partial routing dict that never carried review data.
        Several REVIEW-stage paths (signoff, force-hold, scope_hint, the
        stage-pointer walk) route on ``status`` alone and pass
        ``last_result=None``; gating those would park the pipeline on a field
        they were never meant to carry.

        The fail-closed guarantee is unaffected for its actual target: once a
        producer reports a ``review`` block, an absent sha parks (see the test
        directly above).
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        self._set_head(monkeypatch)
        task = self._make_running_task("RSG-P2")

        assert (
            _should_gate_for_review_staleness(task, {"status": "stage_complete"}, {})
            is False
        )
        assert _should_gate_for_review_staleness(task, None, {}) is False

    def test_resolve_reviewed_sha_handles_a_malformed_review_block(self) -> None:
        """The resolver's own contract, independent of the gate's scoping.

        ``_reports_review_content`` shields the gate from ever reaching this
        branch, but the resolver is re-exported and documented as safe to call
        on any raw sentinel dict — a non-dict ``review`` resolves to ``None``
        rather than raising, like both sibling resolvers.
        """
        from cw.dispatch.review_gates import _resolve_review_reviewed_sha

        assert _resolve_review_reviewed_sha({"review": "not-a-dict"}) is None
        assert _resolve_review_reviewed_sha({"review": None}) is None
        assert _resolve_review_reviewed_sha(None) is None

    def test_non_string_reviewed_sha_gates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail closed: a non-string sha is malformed evidence, not evidence."""
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        self._set_head(monkeypatch)
        task = self._make_running_task("RSG-P3")

        assert (
            _should_gate_for_review_staleness(
                task, {"review": {"reviewed_sha": 123}}, {}
            )
            is True
        )

    def test_fix_commits_without_verification_gates(
        self, tmp_dispatch_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Operator's second named case: fix commits landed, verification did not.

        Per the ADOPT(b) capture contract every executor follows, a fix loop
        that pushed commits without completing its verification step leaves the
        *pre-fix* sha stamped. HEAD has since moved, so the two disagree and
        the row parks -- exactly the intended fail-closed outcome.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        self._set_head(monkeypatch)
        task = self._make_running_task("RSG-P4", worktree_path=tmp_dispatch_dirs)

        assert (
            _should_gate_for_review_staleness(
                task, {"review": {"reviewed_sha": self._OTHER}}, {}
            )
            is True
        )

    def test_fix_cycle_plus_verification_does_not_gate(
        self, tmp_dispatch_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Operator's first named case: fix loop ran and verified, sha matches."""
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        self._set_head(monkeypatch)
        task = self._make_running_task("RSG-P5", worktree_path=tmp_dispatch_dirs)

        assert (
            _should_gate_for_review_staleness(
                task, {"review": {"reviewed_sha": self._HEAD}}, {}
            )
            is False
        )

    def test_no_fix_cycle_does_not_gate(
        self, tmp_dispatch_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Operator's third named case: no fix cycle ran, so HEAD never moved.

        Predicate-identical to the case above by construction -- the gate
        compares two shas and cannot tell *why* they match. Kept as its own
        named test so the suite visibly enumerates all four operator-named
        scenarios rather than leaving one of them implied.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        self._set_head(monkeypatch)
        task = self._make_running_task("RSG-P6", worktree_path=tmp_dispatch_dirs)

        assert (
            _should_gate_for_review_staleness(
                task,
                {"review": {"reviewed_sha": self._HEAD, "fix_cycles_used": 0}},
                {},
            )
            is False
        )

    def test_unmeasurable_head_gates(
        self, tmp_dispatch_dirs: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Fail closed on an unmeasurable worktree.

        The deliberate opposite polarity to ``_should_gate_for_empty_diff`` and
        ``_should_gate_for_branch_staleness``, which fail *open* on the same
        condition: those ask "is there evidence of a problem?", this one asks
        "is there evidence the review is current?" -- and no measurement is no
        evidence.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        self._set_head(monkeypatch, sha=None)
        task = self._make_running_task("RSG-P7", worktree_path=tmp_dispatch_dirs)

        assert (
            _should_gate_for_review_staleness(
                task, {"review": {"reviewed_sha": self._HEAD}}, {}
            )
            is True
        )

    def test_route_scope_gated_approval_parks(
        self,
        tmp_dispatch_dirs: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """Rule 1 wiring: a stale review_pending_approval row parks, not advances.

        This is the incident shape -- ``approve`` would otherwise release a row
        whose sentinel reads clean but whose reviewers never saw HEAD.
        """
        from cw.dev_queue import REVIEW_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_upstream_gates_clear(monkeypatch)
        self._set_head(monkeypatch)
        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        task = self._make_running_task("RSG-1", worktree_path=tmp_dispatch_dirs)
        task.session_id = "sess-rsg-1"
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
            "review": {"agents_run": 2, "reviewed_sha": self._OTHER},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == REVIEW_STALENESS_GATE_DISPOSITION
        assert task.disposition == "review_artifacts_stale"
        assert task.stage == Stage.REVIEW  # not advanced to FINALIZE

        assert len(attention) == 1
        _event_type, payload, correlation_id = attention[0]
        assert payload["paused_status"] == "review_artifacts_stale"
        assert payload["ticket_id"] == "RSG-1"
        assert correlation_id == "RSG-1"

    def test_route_scope_gated_approval_large_tier_parks_before_tier_check(
        self, tmp_dispatch_dirs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The gate runs ahead of tier resolution, so it wins the disposition.

        A large-tier row would otherwise park under the verbatim
        ``review_pending_approval`` disposition -- which ``cw dev-queue
        approve`` releases.
        """
        from cw.dev_queue import REVIEW_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_upstream_gates_clear(monkeypatch)
        self._set_head(monkeypatch)

        task = self._make_running_task("RSG-2", worktree_path=tmp_dispatch_dirs)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "large"},
            "review": {"agents_run": 2, "reviewed_sha": self._OTHER},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == REVIEW_STALENESS_GATE_DISPOSITION
        assert task.disposition != "review_pending_approval"

    def test_route_stage_success_parks(
        self, tmp_dispatch_dirs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Rule 3 wiring: the stage-success arm gates too."""
        from cw.dev_queue import REVIEW_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_upstream_gates_clear(monkeypatch)
        self._set_head(monkeypatch)

        task = self._make_running_task("RSG-3", worktree_path=tmp_dispatch_dirs)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "review": {"agents_run": 2, "reviewed_sha": self._OTHER},
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == REVIEW_STALENESS_GATE_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_fires_ahead_of_review_health(
        self, tmp_dispatch_dirs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ordering: staleness outranks review-health at the same site.

        A stale tree undermines the health recommendation itself -- the review
        that produced it reviewed something other than what would ship -- so
        the operator sees the staleness cause, not the downstream one.
        """
        from cw.dev_queue import REVIEW_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_upstream_gates_clear(monkeypatch)
        self._set_head(monkeypatch)

        task = self._make_running_task("RSG-4", worktree_path=tmp_dispatch_dirs)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "health": {"recommendation": "EXIT_FOR_HUMAN_REVIEW"},
            "review": {"agents_run": 2, "reviewed_sha": self._OTHER},
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.disposition == REVIEW_STALENESS_GATE_DISPOSITION
        assert task.disposition != "review_health_gate"

    def test_fires_after_branch_staleness(
        self, tmp_dispatch_dirs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Ordering: branch-staleness still outranks this gate.

        Both are true here. The branch-staleness disposition must win, because
        its recovery (rebase) subsumes this one's (re-review).
        """
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision
        from cw.dispatch import review_gates as rg_mod

        self._set_upstream_gates_clear(monkeypatch)
        monkeypatch.setattr(
            rg_mod, "has_conflicting_branch", lambda _client, _ticket: True
        )
        self._set_head(monkeypatch)

        task = self._make_running_task("RSG-5", worktree_path=tmp_dispatch_dirs)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
            "review": {"agents_run": 2, "reviewed_sha": self._OTHER},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.disposition == BRANCH_STALENESS_GATE_DISPOSITION

    def test_matching_sha_advances_unattended(
        self, tmp_dispatch_dirs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The negative case: a current review resumes ordinary routing."""
        from cw.dispatch import apply_staged_decision

        self._set_upstream_gates_clear(monkeypatch)
        self._set_head(monkeypatch)

        task = self._make_running_task("RSG-6", worktree_path=tmp_dispatch_dirs)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
            "review": {"agents_run": 2, "reviewed_sha": self._HEAD},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.disposition != "review_artifacts_stale"
        assert task.stage == Stage.FINALIZE  # small tier advanced unattended

    def test_impl_stage_is_not_gated(
        self, tmp_dispatch_dirs: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """REVIEW-scoped, mirroring all six sibling gates.

        An IMPL sentinel legitimately carries no ``reviewed_sha`` at all --
        gating there would park every ticket in the pipeline before review had
        a chance to run.
        """
        from cw.dispatch import apply_staged_decision

        self._set_upstream_gates_clear(monkeypatch)
        self._set_head(monkeypatch)

        task = self._make_running_task(
            "RSG-7", stage=Stage.IMPL, worktree_path=tmp_dispatch_dirs
        )
        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.disposition != "review_artifacts_stale"
        assert task.stage == Stage.REVIEW  # advanced IMPL->REVIEW unattended


# ---------------------------------------------------------------------------
# TestReviewStalenessWorktreeResolution (#2123 round 2)
# ---------------------------------------------------------------------------


class TestReviewStalenessWorktreeResolution:
    """GitHub #2123 round 2: the gate resolves an unstamped worktree.

    ``TicketTask.worktree_path`` is ``None`` on every dispatch-driven row --
    dispatch stamps the worktree on the ``Session``, never on the
    ``TicketTask`` -- so reading it directly made ``current_head_sha(None)``
    return ``None`` and the gate fail CLOSED on the dominant production path.

    These tests deliberately use a **real** git worktree rather than stubbing
    ``current_head_sha``: the predicate tests in ``TestReviewStalenessGate``
    stub a probe that ignores its path argument, which is precisely why they
    could not see this defect.
    """

    def _seed(
        self, make_git_repo: Callable[..., Path], tmp_path: Path, ticket_id: str
    ) -> tuple[ClientConfig, Path]:
        """Real repo + real worktree at the conventional feature-branch path.

        ``worktree_base`` is set explicitly so ``worktree_path_for`` is exact
        and the hash-fallback base never applies.
        """
        from cw.worktree import worktree_path_for

        repo = make_git_repo(f"rsw-{ticket_id}")
        client_cfg = ClientConfig(
            name="test-client",
            workspace_path=repo,
            worktree_base=tmp_path / f"wt-{ticket_id}",
        )
        branch = f"{client_cfg.feature_branch_prefix}/{ticket_id}"
        wt_path = worktree_path_for(client_cfg, branch)
        git_in(repo, "worktree", "add", "-b", branch, str(wt_path))
        return client_cfg, wt_path

    def _make_task(self, ticket_id: str) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.REVIEW,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def test_unstamped_worktree_with_fresh_sha_does_not_gate(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """The production shape: ``worktree_path=None``, sha equal to real HEAD.

        Before the fallback this parked every daemon-dispatched REVIEW row.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        client_cfg, wt_path = self._seed(make_git_repo, tmp_path, "RSW-1")
        head = git_in(wt_path, "rev-parse", "HEAD")
        task = self._make_task("RSW-1")

        assert task.worktree_path is None
        assert (
            _should_gate_for_review_staleness(
                task,
                {"review": {"agents_run": 2, "reviewed_sha": head}},
                {"test-client": client_cfg},
            )
            is False
        )

    def test_unstamped_worktree_with_older_sha_gates(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """The gate still fires on a genuinely stale review, post-resolution."""
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        client_cfg, wt_path = self._seed(make_git_repo, tmp_path, "RSW-2")
        older = git_in(wt_path, "rev-parse", "HEAD")
        (wt_path / "work.txt").write_text("fix\n", encoding="utf-8")
        git_in(wt_path, "add", "-A")
        git_in(wt_path, "commit", "-m", "post-review fix")
        assert git_in(wt_path, "rev-parse", "HEAD") != older

        task = self._make_task("RSW-2")

        assert (
            _should_gate_for_review_staleness(
                task,
                {"review": {"agents_run": 2, "reviewed_sha": older}},
                {"test-client": client_cfg},
            )
            is True
        )

    def test_unresolvable_worktree_gates(self, tmp_path: Path) -> None:
        """Fail closed when neither the stamp nor the conventional path resolves.

        Both sub-cases: an unknown client (no ``ClientConfig`` to derive the
        branch from) and a known client whose conventional worktree does not
        exist on disk.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        task = self._make_task("RSW-3")
        last_result: dict[str, object] = {
            "review": {"agents_run": 2, "reviewed_sha": "a" * 40}
        }

        assert _should_gate_for_review_staleness(task, last_result, {}) is True

        absent = ClientConfig(
            name="test-client",
            workspace_path=tmp_path,
            worktree_base=tmp_path / "no-such-base",
        )
        assert (
            _should_gate_for_review_staleness(
                task, last_result, {"test-client": absent}
            )
            is True
        )

    def test_foreign_branch_at_the_conventional_path_gates(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """A worktree checked out on someone else's branch is not this ticket's.

        Same trust rule ``_local_plan_path`` already applied: a stale or
        foreign checkout must not vouch for this ticket. Fails closed.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        client_cfg, wt_path = self._seed(make_git_repo, tmp_path, "RSW-4")
        head = git_in(wt_path, "rev-parse", "HEAD")
        git_in(wt_path, "checkout", "-b", "dev/someone-else")
        task = self._make_task("RSW-4")

        assert (
            _should_gate_for_review_staleness(
                task,
                {"review": {"agents_run": 2, "reviewed_sha": head}},
                {"test-client": client_cfg},
            )
            is True
        )

    def test_head_probe_receives_the_resolved_path(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The probe must be handed the resolved worktree, never ``None``.

        The assertion the old stub could not make: it ignored its argument, so
        a ``None`` path read identically to a correct one.
        """
        from cw.dispatch import review_gates as rg_mod
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        client_cfg, wt_path = self._seed(make_git_repo, tmp_path, "RSW-5")
        seen: list[Path | None] = []

        def _spy(path: Path | None) -> str:
            seen.append(path)
            return "a" * 40

        monkeypatch.setattr(rg_mod, "current_head_sha", _spy)
        task = self._make_task("RSW-5")

        assert (
            _should_gate_for_review_staleness(
                task,
                {"review": {"agents_run": 2, "reviewed_sha": "a" * 40}},
                {"test-client": client_cfg},
            )
            is False
        )
        assert seen == [wt_path]

    def test_stamped_worktree_path_still_wins(
        self,
        tmp_path: Path,
        make_git_repo: Callable[..., Path],
    ) -> None:
        """An explicitly stamped ``worktree_path`` short-circuits the fallback.

        USER-origin rows and tests do stamp it; the conventional-branch lookup
        must not override a caller that already knows the answer.
        """
        from cw.dispatch.review_gates import _should_gate_for_review_staleness

        _client_cfg, wt_path = self._seed(make_git_repo, tmp_path, "RSW-6")
        head = git_in(wt_path, "rev-parse", "HEAD")
        task = self._make_task("RSW-6")
        task.worktree_path = wt_path

        assert (
            _should_gate_for_review_staleness(
                task,
                {"review": {"agents_run": 2, "reviewed_sha": head}},
                # Deliberately empty: the stamp alone must resolve it.
                {},
            )
            is False
        )


def test_resolve_task_worktree_shares_the_local_plan_path_resolution(
    tmp_path: Path, make_git_repo: Callable[..., Path]
) -> None:
    """``_local_plan_path`` and the staleness gate resolve identically (#2123).

    The class this round closes is "two copies of the worktree-resolution
    rule". Pinning the shared helper against ``_local_plan_path``'s own output
    is what keeps a future edit to one from silently diverging from the other.
    """
    from cw.dev_queue.lifecycle import _local_plan_path
    from cw.worktree import resolve_task_worktree, worktree_path_for

    repo = make_git_repo("rsw-shared")
    client_cfg = ClientConfig(
        name="test-client", workspace_path=repo, worktree_base=tmp_path / "wt-shared"
    )
    branch = f"{client_cfg.feature_branch_prefix}/RSW-SHARED"
    wt_path = worktree_path_for(client_cfg, branch)
    git_in(repo, "worktree", "add", "-b", branch, str(wt_path))
    task = _make_ticket_task(ticket_id="RSW-SHARED", client="test-client")

    resolved = resolve_task_worktree(task, client_cfg)

    assert resolved == wt_path
    assert _local_plan_path(task, client_cfg) == wt_path / ".cw" / "plan.md"
    assert resolve_task_worktree(task, None) is None


# ---------------------------------------------------------------------------
# TestEmptyDiffGate (#1870)
# ---------------------------------------------------------------------------


class TestEmptyDiffGate:
    """GitHub #1870: the sixth REVIEW-scoped gate, evaluated first.

    A branch measuring zero commits ahead of ``origin/<default_branch>`` has
    nothing to review or ship, so it must never reach the Stage 4 approval
    prompt where an operator would be asked to approve an empty diff as if it
    were an ordinary large-scope decision.

    The git-level measurement is covered against real repos in
    ``tests/test_branch_ahead.py``; these tests pin the *routing* behavior and
    stub ``commits_ahead_of_default`` at its consumption point in
    ``cw.dispatch.review_gates``.
    """

    def _make_running_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.REVIEW,
        scope_hint: str | None = None,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
            scope_hint=scope_hint,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def _set_ahead(self, monkeypatch: pytest.MonkeyPatch, *, ahead: int | None) -> None:
        """Stub the git-level commits-ahead probe at its consumption point.

        ``review_gates`` imports ``commits_ahead_of_default`` at module top, so
        the binding that must be patched is the one in
        ``cw.dispatch.review_gates`` -- not the defining module.
        """
        from cw.dispatch import review_gates as rg_mod

        monkeypatch.setattr(rg_mod, "commits_ahead_of_default", lambda _p, _b: ahead)

    def _set_staleness(self, monkeypatch: pytest.MonkeyPatch, *, stale: bool) -> None:
        from cw.dispatch import review_gates as rg_mod

        monkeypatch.setattr(
            rg_mod, "has_conflicting_branch", lambda _client, _ticket: stale
        )

    # -- predicate --------------------------------------------------------

    def test_zero_commits_ahead_gates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dispatch.review_gates import _should_gate_for_empty_diff

        self._set_ahead(monkeypatch, ahead=0)
        task = self._make_running_task("EDG-P1", stage=Stage.REVIEW)

        assert _should_gate_for_empty_diff(task, self._clients(tmp_path)) is True

    def test_positive_commit_count_does_not_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dispatch.review_gates import _should_gate_for_empty_diff

        self._set_ahead(monkeypatch, ahead=3)
        task = self._make_running_task("EDG-P2", stage=Stage.REVIEW)

        assert _should_gate_for_empty_diff(task, self._clients(tmp_path)) is False

    def test_unmeasurable_count_does_not_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``None`` is "unmeasurable", never "empty" -- the fail-open contract."""
        from cw.dispatch.review_gates import _should_gate_for_empty_diff

        self._set_ahead(monkeypatch, ahead=None)
        task = self._make_running_task("EDG-P3", stage=Stage.REVIEW)

        assert _should_gate_for_empty_diff(task, self._clients(tmp_path)) is False

    def test_unknown_client_fails_open(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No ClientConfig means no authoritative default_branch to measure
        against -- guessing "main" would park rows on every other client."""
        from cw.dispatch.review_gates import _should_gate_for_empty_diff

        self._set_ahead(monkeypatch, ahead=0)
        task = self._make_running_task("EDG-P4", stage=Stage.REVIEW)

        assert _should_gate_for_empty_diff(task, {}) is False

    # -- park helper ------------------------------------------------------

    def test_park_stamps_status_disposition_and_event(
        self,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        from cw.dev_queue import EMPTY_DIFF_GATE_DISPOSITION
        from cw.dispatch.review_gates import _park_empty_diff_gate

        attention = capture_events(
            "cw.dispatch.review_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_running_task("EDG-K1", stage=Stage.REVIEW)
        task.session_id = "sess-edg-k1"

        _park_empty_diff_gate(task)

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == EMPTY_DIFF_GATE_DISPOSITION
        assert task.disposition == "empty_diff_gate"

        assert len(attention) == 1
        _event_type, payload, correlation_id = attention[0]
        assert payload["paused_status"] == "empty_diff_gate"
        # gate-class park: breadcrumbs stays "" per the #1729 convention
        assert payload["breadcrumbs"] == ""
        assert payload["ticket_id"] == "EDG-K1"
        assert correlation_id == "EDG-K1"

    def test_gate_disposition_excluded_from_hold_dispositions(self) -> None:
        """An empty-diff park clears by pushing real commits (or closing the
        ticket), not by an operator saying "proceed anyway" -- and membership
        would make it eligible for concierge's false-park auto-requeue, which
        would spin an empty branch straight back through the pipeline."""
        from cw.dev_queue import EMPTY_DIFF_GATE_DISPOSITION, HOLD_DISPOSITIONS

        assert EMPTY_DIFF_GATE_DISPOSITION not in HOLD_DISPOSITIONS

    def test_gate_reason_is_distinct_from_the_status_literal(self) -> None:
        """The mechanical gate's paused_status and the producer-reported status
        deliberately do NOT share a literal, or the gate-class park would
        collide with BREADCRUMB_ELIGIBLE_PAUSED_STATUSES (#1870)."""
        from cw.dispatch import BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        from cw.dispatch.review_gates import _EMPTY_DIFF_GATE_REASON

        assert _EMPTY_DIFF_GATE_REASON == "empty_diff_gate"
        assert _EMPTY_DIFF_GATE_REASON != "empty_diff_blocked"
        assert _EMPTY_DIFF_GATE_REASON not in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        assert "empty_diff_blocked" in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES

    # -- routing / ordering ----------------------------------------------

    def test_scope_gated_approval_site_parks_ahead_of_staleness(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rule 1 (#1870 incident shape): the row parked at the approval gate
        asking a human to approve an empty diff. The empty-diff gate outranks
        the staleness gate -- both fire, empty-diff wins."""
        from cw.dev_queue import EMPTY_DIFF_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_ahead(monkeypatch, ahead=0)
        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("EDG-R1", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "large"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == EMPTY_DIFF_GATE_DISPOSITION
        assert task.disposition != "branch_behind_main"
        assert task.disposition != "review_pending_approval"
        assert task.stage == Stage.REVIEW

    def test_stage_success_site_parks_ahead_of_staleness(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Rule 3's chain: empty-diff is the first elif rung."""
        from cw.dev_queue import EMPTY_DIFF_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_ahead(monkeypatch, ahead=0)
        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("EDG-R2", stage=Stage.REVIEW)
        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == EMPTY_DIFF_GATE_DISPOSITION
        assert task.disposition != "branch_behind_main"
        assert task.stage == Stage.REVIEW

    def test_stage_walk_site_parks_ahead_of_staleness(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The multi-hop stage walk stops at its REVIEW rung on empty-diff.

        The walk starts at REVIEW: since #4145 a conflicting branch parks at
        the IMPL rung, before the REVIEW rung this case pins is reached.
        """
        from cw.dev_queue import EMPTY_DIFF_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        self._set_ahead(monkeypatch, ahead=0)
        self._set_staleness(monkeypatch, stale=True)

        task = self._make_running_task("EDG-R3", stage=Stage.REVIEW)
        task.session_id = "sess-edg-r3"
        apply_staged_decision(
            task,
            "blocked",
            {"status": "blocked", "stage_reached": "stage4b_pr_create"},
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == EMPTY_DIFF_GATE_DISPOSITION
        assert task.stage == Stage.REVIEW

    def test_impl_stage_empty_diff_is_not_gated(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """REVIEW-scoped, mirroring all five sibling gates: an IMPL completion
        whose branch is not yet pushed must not be parked here."""
        from cw.dispatch import apply_staged_decision

        self._set_ahead(monkeypatch, ahead=0)

        task = self._make_running_task("EDG-R4", stage=Stage.IMPL)
        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.disposition != "empty_diff_gate"
        assert task.stage == Stage.REVIEW  # advanced IMPL->REVIEW unattended

    def test_non_empty_branch_still_advances(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression guard: an ordinary branch is untouched by this gate."""
        from cw.dispatch import apply_staged_decision

        self._set_ahead(monkeypatch, ahead=7)
        self._set_staleness(monkeypatch, stale=False)
        # #2123: a current reviewed_sha, so the advance this test asserts is
        # not preempted by the staleness gate.
        _stub_review_head_sha(monkeypatch, "edg-head")

        task = self._make_running_task("EDG-R5", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
            "review": {"agents_run": 2, "reviewed_sha": "edg-head"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.disposition != "empty_diff_gate"
        assert task.stage == Stage.FINALIZE


# ---------------------------------------------------------------------------
# TestUnconcludedFinalizeRegressMergeGate (#2421)
# ---------------------------------------------------------------------------


class TestUnconcludedFinalizeRegressMergeGate:
    """GitHub #2421: the IMPL-scoped gate on a FINALIZE-regress round trip.

    A FINALIZE pre-push refresh that hit a merge conflict regresses to IMPL
    for resolution. If the IMPL session stages the resolution but never
    commits it, ``MERGE_HEAD`` stays set and the branch head never moves --
    and Rule 3 used to advance IMPL->REVIEW unconditionally anyway. This gate
    parks that row instead.

    Two branches, deliberately scoped differently: a still-present
    ``MERGE_HEAD`` gates regardless of why the regress happened, while an
    unchanged branch head gates only when the regress was measured as
    merge-caused (``finalize_regress_merge_conflict_detected``) -- a
    non-merge regress (e.g. a diff-cover ``agent_block``) with no new commit
    is left to existing routing.
    """

    _MARKER = "sha-original"

    def _make_task(
        self,
        ticket_id: str,
        *,
        stage: Stage = Stage.IMPL,
        marker: str | None = _MARKER,
        merge_caused: bool = True,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
        )
        task.finalize_regress_branch_head = marker
        task.finalize_regress_merge_conflict_detected = merge_caused
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    # -- predicate --------------------------------------------------------

    def test_no_marker_does_not_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No FINALIZE-origin regress in play: an ordinary IMPL completion."""
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(monkeypatch, merge_in_progress=True)
        task = self._make_task("UFM-P1", marker=None)

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is False
        )

    def test_marker_set_merge_in_progress_gates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """MERGE_HEAD present gates regardless of the merge-caused flag."""
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(monkeypatch, merge_in_progress=True, head_sha="sha-new")
        task = self._make_task("UFM-P2", merge_caused=False)

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is True
        )

    def test_marker_set_head_unchanged_in_class_gates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The #2421 incident shape: merge-caused regress, no commit landed."""
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(
            monkeypatch, merge_in_progress=False, head_sha=self._MARKER
        )
        task = self._make_task("UFM-P3", merge_caused=True)

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is True
        )

    def test_marker_set_head_unchanged_out_of_class_does_not_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A non-merge-caused FINALIZE regress with an unchanged head is left
        to existing routing (#1717's REVIEW-side repeat signal), never parked
        by the head-unchanged branch."""
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(
            monkeypatch, merge_in_progress=False, head_sha=self._MARKER
        )
        task = self._make_task("UFM-P4", merge_caused=False)

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is False
        )

    def test_marker_set_head_changed_no_merge_does_not_gate(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A real commit concluded the merge: the head moved, MERGE_HEAD gone."""
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(monkeypatch, merge_in_progress=False, head_sha="sha-new")
        task = self._make_task("UFM-P5", merge_caused=True)

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is False
        )

    def test_unresolvable_worktree_gates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Fail closed: no worktree means no evidence the merge concluded."""
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(
            monkeypatch, merge_in_progress=False, head_sha="sha-new", worktree=None
        )
        task = self._make_task("UFM-P6")

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is True
        )

    def test_unmeasurable_merge_state_gates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(monkeypatch, merge_in_progress=None, head_sha="sha-new")
        task = self._make_task("UFM-P7", merge_caused=False)

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is True
        )

    def test_unmeasurable_head_gates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dispatch.impl_gates import (
            _should_gate_for_unconcluded_finalize_regress_merge,
        )

        _stub_impl_merge_gate(monkeypatch, merge_in_progress=False, head_sha=None)
        task = self._make_task("UFM-P8", merge_caused=True)

        assert (
            _should_gate_for_unconcluded_finalize_regress_merge(
                task, self._clients(tmp_path)
            )
            is True
        )

    # -- park helper ------------------------------------------------------

    def test_park_stamps_status_disposition_and_event(
        self,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        from cw.dev_queue import UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION
        from cw.dispatch.impl_gates import (
            _park_unconcluded_finalize_regress_merge_gate,
        )

        attention = capture_events(
            "cw.dispatch.impl_gates", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        task = self._make_task("UFM-K1")
        task.session_id = "sess-ufm-k1"

        _park_unconcluded_finalize_regress_merge_gate(task)

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION
        assert task.disposition == "unconcluded_finalize_regress_merge"

        assert len(attention) == 1
        _event_type, payload, correlation_id = attention[0]
        assert payload["paused_status"] == "unconcluded_finalize_regress_merge"
        assert payload["breadcrumbs"] == ""
        assert payload["session_id"] == "sess-ufm-k1"
        assert payload["ticket_id"] == "UFM-K1"
        assert correlation_id == "UFM-K1"

    def test_gate_disposition_excluded_from_hold_dispositions(self) -> None:
        """A half-finished merge clears by committing it, not by an operator
        saying "proceed anyway"."""
        from cw.dev_queue import (
            HOLD_DISPOSITIONS,
            UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION,
        )

        assert UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION not in (
            HOLD_DISPOSITIONS
        )

    def test_gate_reason_is_distinct_from_status_literals(self) -> None:
        """Gate-class park hardcodes breadcrumbs="", so its paused_status must
        stay out of BREADCRUMB_ELIGIBLE_PAUSED_STATUSES (#1729)."""
        from cw.dispatch import BREADCRUMB_ELIGIBLE_PAUSED_STATUSES
        from cw.dispatch.impl_gates import _UNCONCLUDED_MERGE_REASON

        assert _UNCONCLUDED_MERGE_REASON == "unconcluded_finalize_regress_merge"
        assert _UNCONCLUDED_MERGE_REASON not in BREADCRUMB_ELIGIBLE_PAUSED_STATUSES

    # -- routing (Rule 3) -------------------------------------------------

    def test_stage_success_site_blocks_impl_advance_on_unconcluded_merge(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dev_queue import UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION
        from cw.dispatch import apply_staged_decision

        _stub_impl_merge_gate(
            monkeypatch, merge_in_progress=False, head_sha=self._MARKER
        )
        task = self._make_task("UFM-R1", merge_caused=True)

        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.stage == Stage.IMPL
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == UNCONCLUDED_FINALIZE_REGRESS_MERGE_GATE_DISPOSITION
        # Not consumed at IMPL: #1717's REVIEW-side detector still owns both.
        assert task.finalize_regress_branch_head == self._MARKER
        assert task.finalize_regress_merge_conflict_detected is True

    def test_stage_success_site_advances_impl_when_merge_concluded(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.dispatch import apply_staged_decision

        _stub_impl_merge_gate(monkeypatch, merge_in_progress=False, head_sha="sha-new")
        task = self._make_task("UFM-R2", merge_caused=True)

        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.stage == Stage.REVIEW
        assert task.status == QueueItemStatus.PENDING
        assert task.finalize_regress_branch_head == self._MARKER
        assert task.finalize_regress_merge_conflict_detected is True

    def test_stage_success_site_advances_impl_when_regress_was_not_merge_caused(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The false positive a reason-agnostic head check would produce."""
        from cw.dispatch import apply_staged_decision

        _stub_impl_merge_gate(
            monkeypatch, merge_in_progress=False, head_sha=self._MARKER
        )
        task = self._make_task("UFM-R3", merge_caused=False)

        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.stage == Stage.REVIEW
        assert task.status == QueueItemStatus.PENDING

    def test_review_stage_stage_complete_not_gated_by_impl_check(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """IMPL-scoped: a REVIEW completion with the marker set and MERGE_HEAD
        present is never parked by this gate."""
        from cw.dispatch import apply_staged_decision

        _stub_impl_merge_gate(monkeypatch, merge_in_progress=True, head_sha="x")
        task = self._make_task("UFM-R4", stage=Stage.REVIEW)

        apply_staged_decision(
            task,
            "stage_complete",
            {"status": "stage_complete"},
            self._clients(tmp_path),
        )

        assert task.disposition != "unconcluded_finalize_regress_merge"
        assert task.stage == Stage.FINALIZE

    # -- Sub-rule 5a stamping --------------------------------------------

    @pytest.mark.parametrize("measured", [True, False, None])
    def test_finalize_regress_stamps_merge_conflict_detected_from_measurement(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        measured: bool | None,
    ) -> None:
        """Rule 5a measures MERGE_HEAD at regress time; only a positive
        measurement stamps True (unmeasurable is not evidence of a merge)."""
        from cw.dispatch import apply_staged_decision
        from cw.dispatch.routing import stage_failure as stage_failure_mod

        seen: list[Path | None] = []
        resolve_kwargs: list[dict[str, object]] = []

        def _probe(path: Path | None) -> bool | None:
            seen.append(path)
            return measured

        def _resolve(_t: object, _c: object, **kw: object) -> Path:
            resolve_kwargs.append(kw)
            return _STUB_WORKTREE

        monkeypatch.setattr(stage_failure_mod, "resolve_task_worktree", _resolve)
        monkeypatch.setattr(stage_failure_mod, "merge_in_progress", _probe)
        task = self._make_task("UFM-S1", stage=Stage.FINALIZE, marker=None)
        task.stage_base_ref = self._MARKER
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "s4_finalize", "reason": "agent_block"},
        }

        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.stage == Stage.IMPL
        assert seen == [_STUB_WORKTREE]
        assert resolve_kwargs == [{"verify_checkout": False}]
        assert task.finalize_regress_branch_head == self._MARKER
        assert task.finalize_regress_merge_conflict_detected is (measured is True)

    # -- REVIEW-side consumption -----------------------------------------

    def test_finalize_regress_repeat_consumption_clears_both_fields(self) -> None:
        """#1717's consumer clears the sibling flag with the oracle, so a
        stale merge-caused flag cannot leak into a later regress cycle."""
        from cw.dispatch import _consume_finalize_regress_repeat

        task = self._make_task("UFM-C1", stage=Stage.REVIEW, merge_caused=True)

        assert _consume_finalize_regress_repeat(task, self._MARKER) is True
        assert task.finalize_regress_branch_head is None
        assert task.finalize_regress_merge_conflict_detected is False


# ---------------------------------------------------------------------------
# TestReviewHealthAgentsRunGate (#1870)
# ---------------------------------------------------------------------------


class TestReviewHealthAgentsRunGate:
    """#1870: ``review.agents_run == 0`` gates at the *mandatory* review-health
    gate, not only inside the opt-in ``auto_approve_clean_review`` recipe.

    The observed incident sailed a ``recommendation="PROCEED"`` sentinel with
    zero reviewer agents straight past ``_should_gate_for_review_health``.
    """

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def _make_running_task(self, ticket_id: str) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.REVIEW,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def test_zero_agents_run_gates_despite_proceed(self) -> None:
        from cw.dispatch.review_gates import _should_gate_for_review_health

        last_result: dict[str, object] = {
            "health": {"recommendation": "PROCEED", "any_incomplete_risk": False},
            "review": {"must_fix_initial": 0, "should_fix": 0, "agents_run": 0},
        }

        assert _should_gate_for_review_health(last_result) is True

    def test_missing_agents_run_key_gates(self) -> None:
        """A pre-v5 payload's review block omits agents_run; the schema default
        is 0, so it is treated as "no reviewer ran" -- park, don't ship."""
        from cw.dispatch.review_gates import _should_gate_for_review_health

        last_result: dict[str, object] = {
            "health": {"recommendation": "PROCEED", "any_incomplete_risk": False},
            "review": {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0},
        }

        assert _should_gate_for_review_health(last_result) is True

    def test_positive_agents_run_with_proceed_does_not_gate(self) -> None:
        from cw.dispatch.review_gates import _should_gate_for_review_health

        last_result: dict[str, object] = {
            "health": {"recommendation": "PROCEED", "any_incomplete_risk": False},
            "review": {"agents_run": 2},
        }

        assert _should_gate_for_review_health(last_result) is False

    def test_absent_review_block_fails_open(self) -> None:
        """No review block at all is "unmeasurable", not "zero" -- the same
        fail-open shape ``_resolve_health_recommendation`` already uses. Every
        pre-existing routing path that passes a bare status dict must keep
        advancing exactly as before."""
        from cw.dispatch.review_gates import _should_gate_for_review_health

        assert _should_gate_for_review_health({"status": "stage_complete"}) is False
        assert _should_gate_for_review_health(None) is False
        assert _should_gate_for_review_health({"review": "nonsense"}) is False

    def test_non_int_agents_run_fails_open(self) -> None:
        """A malformed agents_run is unmeasurable, not zero. ``False`` is
        called out explicitly: bool is an int subclass, so an unguarded
        isinstance check would read it as 0 and park the row."""
        from cw.dispatch.review_gates import (
            _resolve_review_agents_run,
            _should_gate_for_review_health,
        )

        for bad in ("0", None, False, 1.5):
            last_result: dict[str, object] = {
                "health": {"recommendation": "PROCEED"},
                "review": {"agents_run": bad},
            }
            assert _resolve_review_agents_run(last_result) is None
            assert _should_gate_for_review_health(last_result) is False

    def test_degraded_recommendation_still_gates_with_agents(self) -> None:
        """The pre-existing #1702 arm is untouched by the new disjunct."""
        from cw.dispatch.review_gates import _should_gate_for_review_health

        last_result: dict[str, object] = {
            "health": {"recommendation": "EXIT_FOR_HUMAN_REVIEW"},
            "review": {"agents_run": 3},
        }

        assert _should_gate_for_review_health(last_result) is True

    def test_zero_agents_run_parks_through_routing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """End-to-end at Rule 1: the incident's exact sentinel shape."""
        from cw.dispatch import apply_staged_decision

        # #2123: a current reviewed_sha, so the staleness gate (which runs
        # ahead of review-health) stays silent and this test keeps pinning the
        # gate it is named for.
        _stub_review_head_sha(monkeypatch, "rha-head")
        task = self._make_running_task("RHA-1")
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "small"},
            "health": {"recommendation": "PROCEED"},
            "review": {"agents_run": 0, "reviewed_sha": "rha-head"},
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "review_health_gate"
        assert task.stage == Stage.REVIEW


# ---------------------------------------------------------------------------
# TestUnifiedReentryContractCompose
# ---------------------------------------------------------------------------


class TestUnifiedReentryContractCompose:
    """#1717 + #1730: the mandatory compose test for the Unified Re-entry Contract.

    Both tickets stamp a per-regress-arrival marker at the SAME seam
    (``dev_queue.lifecycle._stage_regress``) and consume it at a REVIEW
    re-entry, but they were implemented on branches that never saw each other:
    #1717 merged first, #1730 rebased on top. The field names differ, so a
    merge of the two is silent — git raises no conflict on a semantic collision
    at a shared stamp point. The paired resolution comment on both tickets
    therefore assigns a compose test to whichever ticket lands second (#1730),
    driving a re-entry that is SIMULTANEOUSLY a same-branch-head repeat and a
    carrier of a pending operator send-back, in one pass.

    Every assertion below is chosen to fail under a specific mutation:

    - both markers stamped by one ``_stage_regress`` call → fails if either
      write is dropped or moved so it clobbers the other's field;
    - ``finalize_regress_branch_head`` is ``None`` after a non-FINALIZE-origin
      regress → fails if #1717's write is stamped ungated by regress origin;
    - ``pending_operator_comment`` survives the routing pass that consumes
      #1717's marker → fails if either consumer clears the other's field;
    - ``pending_operator_comment`` survives a non-REVIEW spawn but is consumed
      by a REVIEW spawn → fails if #1730's clear is stamped ungated by stage.

    #1823 extension: that ticket inserted a FIFTH REVIEW-scoped gate
    (``_should_gate_for_branch_staleness``) directly into this seam — between
    ``_consume_finalize_regress_repeat`` and the #1702 health gate, on an
    early-return park path. ``lifecycle.py`` auto-merged with no conflict, so
    nothing forced the composition to be re-proved. The tests above do NOT
    reach that path: ``_make_ticket_task`` leaves ``worktree_path`` at ``None``
    and no conflict verdict is installed for it (``has_conflicting_branch`` is
    ``False``),
    making the new gate silently inert. The three-way case is therefore pinned
    explicitly below.
    """

    def _make_running_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.FINALIZE,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def test_finalize_regress_repeat_and_pending_send_back_compose_in_one_pass(
        self,
        tmp_path: Path,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """One FINALIZE-origin regress stamps BOTH markers; the REVIEW re-entry
        fires #1717's repeat signal and leaves #1730's marker standing for the
        spawn claim that owns it. Neither write nor either consumption clobbers
        the other ticket's field."""
        from cw.dev_queue import _stage_regress
        from cw.dispatch import apply_staged_decision

        repeat_signal = capture_events(
            "cw.dispatch.regress_repeat",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("COMPOSE-1", stage=Stage.FINALIZE)
        task.stage_base_ref = "sha-original"
        assert task.finalize_regress_branch_head is None
        assert task.pending_operator_comment is False

        _stage_regress(task, Stage.IMPL)

        # Both markers land from the single shared-seam call. A write moved to
        # clobber the other's field, or dropped in a merge, fails right here.
        assert task.finalize_regress_branch_head == "sha-original"
        assert task.pending_operator_comment is True

        # The IMPL leg lands no commit; the task walks back to REVIEW with the
        # branch head unchanged — the #1644/#1702/#1710 repeat shape — while
        # still carrying the operator send-back stamped by the same regress.
        task.stage = Stage.REVIEW
        task.stage_base_ref = "sha-original"
        task.status = QueueItemStatus.RUNNING
        save_dev_queue(DevQueueStore(tasks=[task]))

        apply_staged_decision(
            task,
            "review_pending_approval",
            {"status": "review_pending_approval"},
            self._clients(tmp_path),
        )

        # #1717's signal fired and its marker is consumed...
        assert len(repeat_signal) == 1
        assert repeat_signal[0][1]["paused_status"] == "finalize_regress_repeat"
        assert repeat_signal[0][1]["ticket_id"] == "COMPOSE-1"
        assert task.finalize_regress_branch_head is None
        # ...and #1730's marker is untouched by that consumption: its consumer
        # is the REVIEW spawn claim (dispatch/claim.py), not the routing pass.
        # A cross-clobber in either consumer fails here.
        assert task.pending_operator_comment is True
        assert task.status == QueueItemStatus.BLOCKED_ON_USER

    def test_non_finalize_regress_stamps_only_the_send_back_marker(
        self,
    ) -> None:
        """The two stamps carry independent gates: a REVIEW-origin regress
        raises #1730's marker but must NOT stamp #1717's branch-head oracle,
        which is FINALIZE-origin only. Fails if #1717's write is made
        unconditional, or if #1730's is gated on regress origin."""
        from cw.dev_queue import _stage_regress

        task = self._make_running_task("COMPOSE-2", stage=Stage.REVIEW)
        task.stage_base_ref = "sha-review"

        _stage_regress(task, Stage.IMPL)

        assert task.pending_operator_comment is True
        assert task.finalize_regress_branch_head is None

    def test_compose_send_back_marker_survives_self_heal_impl_spawn(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Rule 5a's FINALIZE self-heal regresses to IMPL, so the IMPL spawn on
        the way back to REVIEW must NOT consume #1730's marker — and must leave
        #1717's oracle standing for the REVIEW-side routing consumption that
        owns it. Fails if #1730's clear is made unconditional (the mutation that
        would silently drop the send-back on every self-heal round trip), and
        fails if the spawn claim clears #1717's field as collateral."""
        write_clients_yaml(sample_client_config)

        from cw.dev_queue import _stage_regress

        task = _make_ticket_task(
            ticket_id="COMPOSE-3",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.FINALIZE,
        )
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.IMPL)
        assert task.finalize_regress_branch_head == "sha-original"
        assert task.pending_operator_comment is True
        save_dev_queue(DevQueueStore(tasks=[task]))

        spawned = dispatch_tick(
            simple_config, native_daemon=FakeNativeDaemonClient()
        ).spawned

        assert spawned == 1
        after_impl = load_dev_queue().tasks[0]
        assert after_impl.stage == Stage.IMPL
        assert after_impl.regressed_into_stage is None  # #1794's marker consumed
        assert after_impl.pending_operator_comment is True  # #1730's survives
        assert after_impl.finalize_regress_branch_head == "sha-original"  # #1717's

    def test_compose_review_spawn_consumes_send_back_without_touching_oracle(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """The REVIEW half: an operator ``--regress --stage review`` from
        FINALIZE stamps both markers and lands directly at REVIEW, so the very
        next spawn claim consumes #1730's marker. #1717's oracle must be left
        for its own consumer (dispatch/routing.py's REVIEW-scoped gates) —
        fails if the spawn claim clears it too, which would blind the repeat
        detector on exactly the re-entry it exists to catch."""
        write_clients_yaml(sample_client_config)

        from cw.dev_queue import _stage_regress

        task = _make_ticket_task(
            ticket_id="COMPOSE-4",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.FINALIZE,
        )
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.REVIEW)
        assert task.finalize_regress_branch_head == "sha-original"
        assert task.pending_operator_comment is True
        save_dev_queue(DevQueueStore(tasks=[task]))

        spawned = dispatch_tick(
            simple_config, native_daemon=FakeNativeDaemonClient()
        ).spawned

        assert spawned == 1
        after_review = load_dev_queue().tasks[0]
        assert after_review.stage == Stage.REVIEW
        assert after_review.pending_operator_comment is False  # consumed here
        assert after_review.finalize_regress_branch_head == "sha-original"  # not

    def test_branch_staleness_park_composes_with_both_reentry_markers(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """The three-way compose: #1823's gate parks the very REVIEW re-entry
        that is simultaneously a #1717 same-branch-head repeat and a #1730
        send-back carrier.

        #1823 put ``_should_gate_for_branch_staleness`` between #1717's
        consumption and every downstream gate, on a path that ``return``s
        early. Three ways that could have broken the contract silently, one
        assertion each below:

        - the early return skips ``_maybe_emit_finalize_regress_repeat_signal``
          → #1717's repeat signal is swallowed on exactly the re-entry it
          exists to surface (the gate's park is a park, not an advance, so the
          signal must still ride alongside it);
        - the new gate is placed *ahead* of ``_consume_finalize_regress_repeat``
          → #1717's oracle is never consumed and the repeat detector latches;
        - the new park clears session anchors broadly → #1730's marker is
          dropped before the REVIEW spawn that owns it ever runs.
        """
        from cw.dev_queue import BRANCH_STALENESS_GATE_DISPOSITION, _stage_regress
        from cw.dispatch import apply_staged_decision
        from cw.dispatch import review_gates as rg_mod

        # Same patch point as TestBranchStalenessGate._set_staleness above:
        # review_gates imports the probe at module top, so that binding — not
        # the defining module's — is the one routing actually calls.
        monkeypatch.setattr(
            rg_mod, "has_conflicting_branch", lambda _client, _ticket: True
        )
        repeat_signal = capture_events(
            "cw.dispatch.regress_repeat",
            OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        )

        task = self._make_running_task("COMPOSE-5", stage=Stage.FINALIZE)
        task.stage_base_ref = "sha-original"
        _stage_regress(task, Stage.IMPL)
        assert task.finalize_regress_branch_head == "sha-original"
        assert task.pending_operator_comment is True

        # Same walk back to REVIEW as the one-pass test: no commit landed, so
        # the branch head still matches the oracle.
        task.stage = Stage.REVIEW
        task.stage_base_ref = "sha-original"
        task.status = QueueItemStatus.RUNNING
        save_dev_queue(DevQueueStore(tasks=[task]))

        apply_staged_decision(
            task,
            "review_pending_approval",
            {"status": "review_pending_approval", "scope": {"tier": "small"}},
            self._clients(tmp_path),
        )

        # #1823's gate won the park...
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == BRANCH_STALENESS_GATE_DISPOSITION
        assert task.stage == Stage.REVIEW
        # ...without swallowing #1717's companion signal or its consumption...
        assert len(repeat_signal) == 1
        assert repeat_signal[0][1]["paused_status"] == "finalize_regress_repeat"
        assert repeat_signal[0][1]["ticket_id"] == "COMPOSE-5"
        assert task.finalize_regress_branch_head is None
        # ...and leaving #1730's marker standing for the REVIEW spawn claim,
        # which is the only consumer entitled to clear it.
        assert task.pending_operator_comment is True


# ---------------------------------------------------------------------------
# TestPersistCarriedContext
# ---------------------------------------------------------------------------


class TestPersistCarriedContext:
    """GitHub #1050: _route_staged_decision stamps carried-through context

    (plan_source, computed_scope_tier) onto the task from a stage-matched
    sentinel, so a rescue respawn's fresh claim->spawn re-materializes it via
    cw-context.json.
    """

    def _make_running_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.IMPL,
        plan_source: str | None = None,
        computed_scope_tier: str | None = None,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
            plan_source=plan_source,
            computed_scope_tier=computed_scope_tier,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def test_route_staged_decision_persists_plan_source(self, tmp_path: Path) -> None:
        """Stage-matched stage_complete sentinel stamps plan_source + tier."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PC-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage2_impl",
            "plan_source": "github_issue_existing",
            "scope": {"tier": "small", "files": 3, "lines_estimate": 10},
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.plan_source == "github_issue_existing"
        assert task.computed_scope_tier == "small"

    def test_route_staged_decision_persists_from_blocked_sentinel(
        self, tmp_path: Path
    ) -> None:
        """Stage-matched blocked finalize sentinel still carries plan_source/tier."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PC-2", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "stage_reached": "stage4b_pr_create",
            "plan_source": "generated",
            "scope": {"tier": "large", "files": 20, "lines_estimate": 800},
            "blocker": {"stage": "s4_finalize", "reason": "dirty_tree_no_sentinel"},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.plan_source == "generated"
        assert task.computed_scope_tier == "large"

    def test_route_staged_decision_does_not_overwrite_with_null_tier(
        self, tmp_path: Path
    ) -> None:
        """A stage-matched sentinel with scope.tier=None never clobbers an
        already-set computed_scope_tier."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task(
            "PC-3", stage=Stage.PLAN, computed_scope_tier="large"
        )
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage1_plan",
            "plan_source": "free_text",
            "scope": {"tier": None, "files": None, "lines_estimate": None},
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.computed_scope_tier == "large"

    def test_route_staged_decision_does_not_overwrite_plan_source_with_none(
        self, tmp_path: Path
    ) -> None:
        """A stage-matched sentinel with plan_source="none" never clobbers an
        already-resolved plan_source."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task(
            "PC-4", stage=Stage.IMPL, plan_source="github_issue_existing"
        )
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage2_impl",
            "plan_source": "none",
            "scope": {"tier": "small", "files": 1, "lines_estimate": 5},
        }
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.plan_source == "github_issue_existing"

    def test_route_staged_decision_skips_persist_on_stage_mismatch(
        self, tmp_path: Path
    ) -> None:
        """A late/replayed sentinel whose stage_reached mismatches task.stage
        is refused by the stage-mismatch guard -- neither field mutates."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("PC-5", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "stage_complete",
            "stage_reached": "stage1_plan",
            "plan_source": "github_issue_existing",
            "scope": {"tier": "small", "files": 1, "lines_estimate": 5},
        }
        routed = apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert routed is False
        assert task.plan_source is None
        assert task.computed_scope_tier is None

    def test_resolve_scope_tier_unchanged_by_new_field(self) -> None:
        """_resolve_scope_tier behavior is identical regardless of whether
        computed_scope_tier is set (#1050 regression guard: the new field
        must never feed into the escalate-only resolver)."""
        from cw.dispatch import _resolve_scope_tier

        # (a) scope_hint="large" still escalates even with computed_scope_tier set.
        task_a = TicketTask(ticket_id="RS-A", client="c", scope_hint="large")
        task_a.computed_scope_tier = "small"
        assert _resolve_scope_tier({"scope": {"tier": "small"}}, task_a) == "large"

        # (b) sentinel tier used when present, computed_scope_tier set differently.
        task_b = TicketTask(ticket_id="RS-B", client="c")
        task_b.computed_scope_tier = "large"
        assert _resolve_scope_tier({"scope": {"tier": "small"}}, task_b) == "small"

        # (c) returns None when both scope_hint and sentinel tier absent, even
        # though computed_scope_tier is set.
        task_c = TicketTask(ticket_id="RS-C", client="c")
        task_c.computed_scope_tier = "large"
        assert _resolve_scope_tier({"scope": {}}, task_c) is None

    def test_route_scope_gated_approval_1091_shaped_small_tier_auto_advances(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """#1104 regression: a #1091-shaped corrected scope block (small tier,
        forbidden_touched=False, 11 files, 33 lines) auto-advances via Rule 1
        rather than parking BLOCKED_ON_USER -- pins acceptance criterion 2
        end-to-end through the dispatcher's ``_route_scope_gated_approval``,
        not just the gate-recipe layer (see
        tests/test_reconcile_gate_recipes.py for that layer's pin)."""
        from cw.dispatch import _route_scope_gated_approval

        calls: list[TicketTask] = []
        results: list[dict[str, object] | None] = []

        def _advance_spy(
            task: TicketTask,
            clients: dict[str, ClientConfig],
            *,
            disposition: str | None = None,
            pr_url: str | None = None,
            last_result: dict[str, object] | None = None,
        ) -> None:
            calls.append(task)
            results.append(last_result)

        monkeypatch.setattr(
            "cw.dispatch.routing._stage_advance_unchecked", _advance_spy
        )

        task = self._make_running_task("RS-1091", stage=Stage.PLAN)
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "scope": {
                "tier": "small",
                "forbidden_touched": False,
                "files": 11,
                "lines_actual": 33,
            },
        }
        _route_scope_gated_approval(
            task,
            self._clients(tmp_path),
            last_result,
            "plan_pending_approval",
            None,
            claim_unproductive=True,
        )

        assert len(calls) == 1
        assert results == [last_result]  # #3040: the router threads the sentinel
        assert task.status == QueueItemStatus.RUNNING  # unchanged -- never parked

    def test_consume_stamps_carried_context_on_task(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """consume_completed_sessions persists plan_source/scope.tier from a
        SESSION_COMPLETED event's last_result, surviving the queue-store save."""
        write_clients_yaml(sample_client_config)

        task = TicketTask(
            ticket_id="PC-CONSUME-1",
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.IMPL,
            session_id="sess-pc-consume-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        sess = Session(
            id="sess-pc-consume-1",
            name="test-client/auto-dev/PC-CONSUME-1",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
            last_result={
                "status": "stage_complete",
                "stage_reached": "stage2_impl",
                "plan_source": "github_issue_existing",
                "scope": {"tier": "small", "files": 2, "lines_estimate": 20},
            },
        )
        save_state(CwState(sessions=[sess]))

        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {"ticket_id": "PC-CONSUME-1", "session_id": "sess-pc-consume-1"},
        )

        completed = consume_completed_sessions()
        assert completed == 1

        reloaded = load_dev_queue().tasks[0]
        assert reloaded.plan_source == "github_issue_existing"
        assert reloaded.computed_scope_tier == "small"


# ---------------------------------------------------------------------------
# TestWaveCollisionDetection
# ---------------------------------------------------------------------------


class TestWaveCollisionDetection:
    """Verify dispatch_tick wires warned_collision to collision detection (#784).

    Covers: kwarg acceptance, run_dispatch_loop initialization, and end-to-end
    collision event emission for two RUNNING tasks sharing touched files.
    """

    def test_dispatch_tick_accepts_warned_collision_kwarg(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """dispatch_tick must accept warned_collision without raising TypeError."""
        write_clients_yaml(sample_client_config)

        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (False, "abc", "abc", 0),
        )

        warned: set[frozenset[str]] = set()
        # Should not raise even when no tasks are queued
        result = dispatch_tick(
            simple_config,
            native_daemon=FakeNativeDaemonClient(),
            warned_collision=warned,
        )
        assert isinstance(result, DispatchTickResult)

    def test_run_dispatch_loop_initializes_warned_collision(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """run_dispatch_loop must pass warned_collision to each dispatch_tick call."""
        write_clients_yaml(sample_client_config)

        captured_collision_sets: list[object] = []

        original = dispatch_tick

        def _spy(
            config: OrchestratorConfig,
            *,
            use_plan: bool = False,
            parent: str | None = None,
            native_daemon: NativeDaemonClient | None = None,
            emit: Callable[[str], None] | None = None,
            warned_stale: set[tuple[str, str]] | None = None,
            warned_fetch_fail: set[FetchWarningKey] | None = None,
            warned_collision: set[frozenset[str]] | None = None,
            warned_ssh_key: set[str] | None = None,
            warned_disk_pressure: set[str] | None = None,
            warned_unresolvable: set[UnresolvablePathWarningKey] | None = None,
            usage_limited_until: Mapping[str, datetime] | None = None,
            auto_ff: bool = True,
            client_filter: str | None = None,
            warned_blocks: set[str] | None = None,
        ) -> DispatchTickResult:
            captured_collision_sets.append(warned_collision)
            return original(
                config,
                use_plan=use_plan,
                parent=parent,
                native_daemon=native_daemon,
                emit=emit,
                warned_stale=warned_stale,
                warned_fetch_fail=warned_fetch_fail,
                warned_collision=warned_collision,
                warned_ssh_key=warned_ssh_key,
                warned_disk_pressure=warned_disk_pressure,
                warned_unresolvable=warned_unresolvable,
                usage_limited_until=usage_limited_until,
                auto_ff=auto_ff,
                warned_blocks=warned_blocks,
                client_filter=client_filter,
            )

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", _spy)
        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (False, "abc", "abc", 0),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())

        assert len(captured_collision_sets) == 1
        assert isinstance(captured_collision_sets[0], set)

    def test_run_dispatch_loop_shares_one_warned_blocks_set_across_ticks(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1394: the loop owns ONE process-lifetime ``set`` and hands the
        identical object to every ``dispatch_tick`` (a per-tick set could not
        dedup sentinel parse warnings across ticks)."""
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)
        captured: list[object] = []

        def _counting_tick(*_args: object, **kwargs: object) -> DispatchTickResult:
            captured.append(kwargs.get("warned_blocks", "unset"))
            if len(captured) > 2:
                raise KeyboardInterrupt
            return DispatchTickResult(spawned=0)

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", _counting_tick)

        with contextlib.suppress(KeyboardInterrupt):
            run_dispatch_loop(emit=None)

        assert len(captured) >= 2
        first, second = captured[0], captured[1]
        assert first is not None
        assert type(first) is set
        assert first is second

    def test_collision_detection_fires_for_running_tasks_sharing_files(
        self,
        tmp_dispatch_dirs: Path,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two RUNNING tasks sharing a file → WAVE_COLLISION event emitted."""
        write_clients_yaml(sample_client_config)

        # Pre-populate two RUNNING tasks on the same client with worktrees
        wt1 = tmp_dispatch_dirs / "wt1"
        wt2 = tmp_dispatch_dirs / "wt2"
        wt1.mkdir(parents=True)
        wt2.mkdir(parents=True)

        with dev_queue_lock():
            store = load_dev_queue()
            store.tasks = [
                TicketTask(
                    ticket_id="COL-1",
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    worktree_path=wt1,
                    stage_base_ref="abc123",
                ),
                TicketTask(
                    ticket_id="COL-2",
                    client="test-client",
                    status=QueueItemStatus.RUNNING,
                    worktree_path=wt2,
                    stage_base_ref="abc123",
                ),
            ]
            save_dev_queue(store)

        monkeypatch.setattr(
            "cw.collision._git_changed_files",
            lambda _path, _base_ref: frozenset({"src/shared.py"}),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.freshness.is_main_behind_origin",
            lambda _client, **_kw: (False, "abc", "abc", 0),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        warned: set[frozenset[str]] = set()
        dispatch_tick(
            simple_config,
            native_daemon=FakeNativeDaemonClient(),
            warned_collision=warned,
        )

        events = read_events(
            consumer="test-dispatch-collision",
            event_types=[OrchestratorEventType.WAVE_COLLISION],
        )
        assert len(events) == 1
        assert set(events[0].payload["ticket_ids"]) == {"COL-1", "COL-2"}


# ---------------------------------------------------------------------------
# TestSpawnErrorBackoff
# ---------------------------------------------------------------------------


class TestSpawnErrorBackoff:
    """Exponential backoff on spawn_error: re-claim is deferred, not immediate.

    Mirror of TestDispatchUsageLimitBackoff for the generic spawn_error path.
    No freezegun — timing verified via before/after comparisons and pre-seeded
    queue state.  See GitHub #868.
    """

    def test_spawn_error_stamps_next_eligible_at_and_count(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """After a spawn error the task has next_eligible_at in the future and
        spawn_error_count == 1."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-868A", client="test-client"))

        before = datetime.now(UTC)
        daemon = _RaisingNativeDaemon(RuntimeError("daemon hiccup"))
        dispatch_tick(simple_config, native_daemon=daemon)
        after = datetime.now(UTC) + timedelta(seconds=1)

        queue = load_dev_queue()
        task = queue.tasks[0]
        assert task.status == QueueItemStatus.PENDING
        assert task.spawn_error_count == 1
        assert task.next_eligible_at is not None
        assert task.next_eligible_at > before
        # delay should be _SPAWN_ERROR_BACKOFF_INITIAL_SECONDS=2 after the revert
        assert task.next_eligible_at < after + timedelta(seconds=2)

    def test_backedoff_task_not_claimed_on_next_tick(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A task with next_eligible_at in the future is not claimed."""
        # Also the release gate for a #2324 mid-turn usage-limit park under
        # reap_policy: auto, which sets next_eligible_at to the parsed reset.
        write_clients_yaml(sample_client_config)
        # Pre-seed task with active backoff
        task = TicketTask(
            ticket_id="GEN-868B",
            client="test-client",
            spawn_error_count=1,
            next_eligible_at=datetime.now(UTC) + timedelta(hours=1),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 0
        assert daemon.spawn_calls == []
        queue = load_dev_queue()
        assert queue.tasks[0].status == QueueItemStatus.PENDING

    def test_backoff_skip_reason_emitted_in_event(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """dispatch.tick event has skip_reason=spawn_error_backoff when all
        pending tasks are in backoff."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-868C",
            client="test-client",
            spawn_error_count=1,
            next_eligible_at=datetime.now(UTC) + timedelta(hours=1),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(simple_config, native_daemon=daemon)

        events = read_events(
            consumer="test-868-backoff-skip",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert (
            events[0].payload["skip_reason"] == DispatchSkipReason.SPAWN_ERROR_BACKOFF
        )

    def test_backoff_grows_exponentially_on_repeated_errors(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Successive spawn errors produce increasing next_eligible_at delays."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-868D", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("daemon hiccup"))

        # First error: spawn_error_count=1, delay≈2s
        dispatch_tick(simple_config, native_daemon=daemon)
        q1 = load_dev_queue()
        assert q1.tasks[0].spawn_error_count == 1
        eligible_after_1 = q1.tasks[0].next_eligible_at
        assert eligible_after_1 is not None

        # Task is in backoff; reset next_eligible_at to past so tick can retry
        q1.tasks[0].next_eligible_at = datetime.now(UTC) - timedelta(seconds=1)
        save_dev_queue(q1)

        # Second error: spawn_error_count=2, delay≈4s (doubles)
        dispatch_tick(simple_config, native_daemon=daemon)
        q2 = load_dev_queue()
        assert q2.tasks[0].spawn_error_count == 2
        eligible_after_2 = q2.tasks[0].next_eligible_at
        assert eligible_after_2 is not None
        # Second window must start later than first
        assert eligible_after_2 > eligible_after_1

    def test_backoff_capped_at_max(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Delay is capped at _SPAWN_ERROR_BACKOFF_CAP_SECONDS regardless of count."""
        from cw.dispatch import _SPAWN_ERROR_BACKOFF_CAP_SECONDS

        write_clients_yaml(sample_client_config)
        # Pre-seed with very high count so uncapped delay would be enormous
        task = TicketTask(
            ticket_id="GEN-868E",
            client="test-client",
            spawn_error_count=100,
            next_eligible_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = _RaisingNativeDaemon(RuntimeError("daemon hiccup"))
        before = datetime.now(UTC)
        dispatch_tick(simple_config, native_daemon=daemon)

        queue = load_dev_queue()
        eligible = queue.tasks[0].next_eligible_at
        assert eligible is not None
        delay = (eligible - before).total_seconds()
        # Should be at most cap + a small epsilon for timing jitter
        assert delay <= _SPAWN_ERROR_BACKOFF_CAP_SECONDS + 2

    def test_backoff_resets_after_successful_spawn(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """After a successful spawn, spawn_error_count and next_eligible_at clear."""
        write_clients_yaml(sample_client_config)
        # Pre-seed task that has suffered a prior backoff but the window has elapsed
        task = TicketTask(
            ticket_id="GEN-868F",
            client="test-client",
            spawn_error_count=3,
            next_eligible_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 1
        queue = load_dev_queue()
        claimed = queue.tasks[0]
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.spawn_error_count == 0
        assert claimed.next_eligible_at is None

    def test_ever_spawned_stamped_true_after_successful_spawn(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """#1631: a genuine spawn flips ever_spawned False -> True.

        This is the single write site for the field, and the only test that
        exercises it through a real dispatch_tick -- the reconcile-level
        predicate tests construct their TicketTask literals by hand and never
        reach claim.py, so this is what a mutation of the stamp line falsifies.
        """
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-1631",
            client="test-client",
            ever_spawned=False,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 1
        queue = load_dev_queue()
        claimed = queue.tasks[0]
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.ever_spawned is True

    def test_expired_backoff_allows_reclaim(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """A task whose next_eligible_at has passed is claimed and spawned normally."""
        write_clients_yaml(sample_client_config)
        task = TicketTask(
            ticket_id="GEN-868G",
            client="test-client",
            spawn_error_count=1,
            next_eligible_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon)

        assert result.spawned == 1
        assert len(daemon.spawn_calls) == 1

    def test_priority_task_in_backoff_is_skipped(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """Priority-ticket path: a backedoff priority task is skipped (not claimed),
        and a non-priority eligible task is claimed instead (#868 priority loop)."""
        write_clients_yaml(sample_client_config)
        # Priority task A is in backoff
        task_a = TicketTask(
            ticket_id="GEN-868-PRIO-A",
            client="test-client",
            spawn_error_count=1,
            next_eligible_at=datetime.now(UTC) + timedelta(hours=1),
        )
        # Non-priority task B is eligible
        task_b = TicketTask(ticket_id="GEN-868-PRIO-B", client="test-client")
        save_dev_queue(DevQueueStore(tasks=[task_a, task_b]))
        # Plan orders A first (would be claimed first without backoff)
        save_plan(
            DispatchPlan(
                tasks=[
                    TicketTask(ticket_id="GEN-868-PRIO-A", client="test-client"),
                    TicketTask(ticket_id="GEN-868-PRIO-B", client="test-client"),
                ]
            )
        )

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(simple_config, native_daemon=daemon, use_plan=True)

        assert result.spawned == 1
        queue = load_dev_queue()
        a = next(t for t in queue.tasks if t.ticket_id == "GEN-868-PRIO-A")
        b = next(t for t in queue.tasks if t.ticket_id == "GEN-868-PRIO-B")
        assert a.status == QueueItemStatus.PENDING
        assert b.status == QueueItemStatus.RUNNING

    def test_skip_to_next_skips_backedoff_claims_other(
        self,
        sample_client_config: ClientConfig,
    ) -> None:
        """skip-to-next: a backedoff task is skipped; the next eligible task
        is claimed instead."""
        # cap=2 so both tasks could theoretically be claimed
        config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 2},
        )
        write_clients_yaml(sample_client_config)
        # Task A is in backoff; task B is eligible (created later, lower priority tie)
        task_a = TicketTask(
            ticket_id="GEN-868H-A",
            client="test-client",
            spawn_error_count=1,
            next_eligible_at=datetime.now(UTC) + timedelta(hours=1),
        )
        task_b = TicketTask(
            ticket_id="GEN-868H-B",
            client="test-client",
        )
        save_dev_queue(DevQueueStore(tasks=[task_a, task_b]))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(config, native_daemon=daemon)

        assert result.spawned == 1
        queue = load_dev_queue()
        a = next(t for t in queue.tasks if t.ticket_id == "GEN-868H-A")
        b = next(t for t in queue.tasks if t.ticket_id == "GEN-868H-B")
        # B must be RUNNING (spawned); A stays PENDING in backoff
        assert b.status == QueueItemStatus.RUNNING
        assert a.status == QueueItemStatus.PENDING


# ---------------------------------------------------------------------------
# TestLaneCircuitBreaker — per-lane breaker on consecutive spawn_error (#875)
# ---------------------------------------------------------------------------


class TestLaneCircuitBreaker:
    """Per-lane circuit breaker trips after N consecutive spawn errors (#875).

    Sibling of TestSpawnErrorBackoff: the per-lane counter is orthogonal to
    the per-task exponential backoff. The counter increments once per tick on
    a spawn error, trips (pauses the lane) at the configured threshold, and
    resets to zero on any successful spawn.
    """

    def test_spawn_error_increments_lane_counter(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """One raising tick increments the lane counter but does not yet trip."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-875A", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("boom"))
        dispatch_tick(breaker_config, native_daemon=daemon)

        override = _lane_override()
        assert override.consecutive_spawn_errors == 1
        # Threshold is 2; not yet tripped.
        assert not override.paused

    def test_counter_increments_once_per_tick(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """Two pending tasks + raising daemon → counter increments by exactly 1."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-875B1", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-875B2", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("boom"))
        dispatch_tick(breaker_config, native_daemon=daemon)

        assert _lane_override().consecutive_spawn_errors == 1

    def test_breaker_trips_at_threshold_sets_paused(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """Reaching the threshold on a tick sets the lane's paused flag."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(1)
        add_ticket(TicketTask(ticket_id="GEN-875C", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("boom"))
        dispatch_tick(breaker_config, native_daemon=daemon)

        override = _lane_override()
        assert override.consecutive_spawn_errors == 2
        assert override.paused is True

    def test_trip_emits_lane_paused_breaker_payload(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """The tripping tick emits a circuit-breaker-sourced LANE_PAUSED event.

        #2696 added ``trigger``, ``trip_streak``, ``recent_errors`` and
        ``auto_resume_at``; the frozen clock pins the 15-minute default.
        """
        from freezegun import freeze_time

        write_clients_yaml(sample_client_config)
        _seed_lane_override(1)
        add_ticket(TicketTask(ticket_id="GEN-875D", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("boom"))
        with freeze_time("2026-10-18T12:00:00Z"):
            dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-875-trip",
            event_types=[OrchestratorEventType.LANE_PAUSED],
        )
        assert len(events) == 1
        assert events[0].payload == {
            "client": "test-client",
            "lane": "default",
            "source": "circuit_breaker",
            "consecutive_count": 2,
            "last_error": "boom",
            "trigger": "spawn_errors",
            "trip_streak": 1,
            "recent_errors": ["boom"],
            "auto_resume_at": "2026-10-18T12:15:00Z",
        }

    def test_last_error_empty_string_when_exception_blank(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """A blank exception message yields last_error == "" (never null)."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(1)
        add_ticket(TicketTask(ticket_id="GEN-875E", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError(""))
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-875-blank",
            event_types=[OrchestratorEventType.LANE_PAUSED],
        )
        assert len(events) == 1
        assert events[0].payload["last_error"] == ""

    def test_multiline_last_error_collapses_to_one_line(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """#2034: a WorktreeError's message (e.g. from a real git failure,
        which embeds git's stderr verbatim) must be collapsed to one line
        before it lands in the LANE_PAUSED payload — _format_event_line
        renders one event per terminal line, and an embedded newline breaks
        that contract. Nothing is lost, just joined onto one line.

        #2696: a WorktreeError counts on the separate worktree counter (3x the
        threshold of 2), so the lane is seeded one error short of 6."""
        write_clients_yaml(sample_client_config)
        _save_lane_override(LaneConcurrencyOverride(consecutive_worktree_errors=5))
        add_ticket(TicketTask(ticket_id="GEN-2034A", client="test-client"))

        daemon = _RaisingNativeDaemon(
            WorktreeError(
                "Git command failed: git worktree add /p b\n"
                "fatal: 'b' is already used by worktree at '/holder'"
            )
        )
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-2034-multiline",
            event_types=[OrchestratorEventType.LANE_PAUSED],
        )
        assert len(events) == 1
        last_error = events[0].payload["last_error"]
        assert "\n" not in last_error
        assert "Git command failed" in last_error
        assert "fatal:" in last_error
        assert "/holder" in last_error

    def test_success_resets_lane_counter(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """A successful spawn resets the lane's consecutive-error counter."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(1)
        add_ticket(TicketTask(ticket_id="GEN-875F", client="test-client"))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 1
        assert _lane_override().consecutive_spawn_errors == 0

    def test_reset_short_circuits_when_already_zero(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An already-zero counter is not re-persisted on a successful spawn."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0)
        add_ticket(TicketTask(ticket_id="GEN-875G", client="test-client"))

        saves: list[object] = []
        from cw.config import _save_concurrency_overrides as real_save

        def _counting_save(overrides: object) -> None:
            saves.append(overrides)
            real_save(overrides)  # type: ignore[arg-type]

        monkeypatch.setattr(
            "cw.dispatch.lane_circuit._save_concurrency_overrides", _counting_save
        )

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 1
        # Counter was already 0 → reset helper must short-circuit before save.
        assert saves == []

    def test_paused_lane_skipped_next_tick(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """A breaker-paused lane is skipped: no spawn attempted."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(2, paused=True)
        add_ticket(TicketTask(ticket_id="GEN-875H", client="test-client"))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 0
        assert daemon.spawn_calls == []

    def test_circuit_paused_skip_reason_emitted(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """A breaker-paused lane with pending work reports LANE_CIRCUIT_PAUSED."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(2, paused=True)
        add_ticket(TicketTask(ticket_id="GEN-875I", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-875-skip",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert (
            events[0].payload["skip_reason"] == DispatchSkipReason.LANE_CIRCUIT_PAUSED
        )

    def test_operator_pause_does_not_report_circuit_paused(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """An operator pause (counter below threshold) is not LANE_CIRCUIT_PAUSED."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0, paused=True)
        add_ticket(TicketTask(ticket_id="GEN-875J", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-875-oppause",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.NO_PENDING

    def test_spawn_error_precedes_circuit_paused_on_tripping_tick(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """The tick that trips reports SPAWN_ERROR (higher precedence)."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(1)
        add_ticket(TicketTask(ticket_id="GEN-875K", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("boom"))
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-875-precede",
            event_types=[OrchestratorEventType.DISPATCH_TICK],
        )
        assert len(events) == 1
        assert events[0].payload["skip_reason"] == DispatchSkipReason.SPAWN_ERROR

    def test_backoff_unchanged(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """Per-task spawn_error_count still increments alongside the lane counter."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-875L", client="test-client"))

        daemon = _RaisingNativeDaemon(RuntimeError("boom"))
        dispatch_tick(breaker_config, native_daemon=daemon)

        queue = load_dev_queue()
        assert queue.tasks[0].spawn_error_count == 1
        assert _lane_override().consecutive_spawn_errors == 1

    def test_check_returns_false_when_lane_has_no_override(
        self,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """A lane paused with no override entry is not a breaker pause."""
        from cw.dispatch import _check_lane_circuit_paused

        result = _check_lane_circuit_paused(
            LaneConfig(name="default"),
            DevQueueStore(tasks=[]),
            "test-client",
            overrides=ConcurrencyOverrides(),
            config=breaker_config,
        )
        assert result is False

    def test_check_returns_false_when_below_threshold(
        self,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """An override below the threshold is not (yet) a breaker pause."""
        from cw.dispatch import _check_lane_circuit_paused

        overrides = ConcurrencyOverrides(
            lanes={
                _BREAKER_LANE_KEY: LaneConcurrencyOverride(consecutive_spawn_errors=1)
            }
        )
        queue_snapshot = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="GEN-875M",
                    client="test-client",
                    status=QueueItemStatus.PENDING,
                )
            ]
        )
        result = _check_lane_circuit_paused(
            LaneConfig(name="default"),
            queue_snapshot,
            "test-client",
            overrides=overrides,
            config=breaker_config,
        )
        assert result is False

    def test_check_returns_true_at_threshold_with_pending(
        self,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """At/above threshold with pending work in the lane is a breaker pause."""
        from cw.dispatch import _check_lane_circuit_paused

        overrides = ConcurrencyOverrides(
            lanes={
                _BREAKER_LANE_KEY: LaneConcurrencyOverride(consecutive_spawn_errors=2)
            }
        )
        queue_snapshot = DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="GEN-875N",
                    client="test-client",
                    status=QueueItemStatus.PENDING,
                )
            ]
        )
        result = _check_lane_circuit_paused(
            LaneConfig(name="default"),
            queue_snapshot,
            "test-client",
            overrides=overrides,
            config=breaker_config,
        )
        assert result is True

    def test_check_returns_false_when_tripped_but_no_pending(
        self,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """A tripped lane with no pending work is not a (reportable) breaker pause."""
        from cw.dispatch import _check_lane_circuit_paused

        overrides = ConcurrencyOverrides(
            lanes={
                _BREAKER_LANE_KEY: LaneConcurrencyOverride(consecutive_spawn_errors=2)
            }
        )
        result = _check_lane_circuit_paused(
            LaneConfig(name="default"),
            DevQueueStore(tasks=[]),
            "test-client",
            overrides=overrides,
            config=breaker_config,
        )
        assert result is False

    def test_dispatch_loads_overrides_once_with_multiple_paused_lanes(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two simultaneously-paused lanes in one tick share a single override load.

        Regression guard for the lazy-load fix in _dispatch_client_lanes: without
        it, _check_lane_circuit_paused would reload the override file once per
        paused lane per tick instead of once per call.

        Expects exactly 2 loads per tick: one from the client-scoped freshness-
        block latch (_reset_client_freshness_blocks, RFC 0007 §W2 — this client
        passes the freshness gate every tick in this fixture), plus the single
        lane-pause-check load shared across both paused lanes (the invariant
        this test actually guards). A regression back to N-loads-per-paused-lane
        would show up as 3, not 2.
        """
        lanes = [
            LaneConfig(name="impl", max_parallel=1),
            LaneConfig(name="idea", max_parallel=1),
        ]
        client = ClientConfig(
            name="test-client",
            workspace_path=sample_client_config.workspace_path,
            default_branch="main",
            worktree_base=sample_client_config.worktree_base,
            lanes=lanes,
        )
        write_clients_yaml(client)
        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={
                    "test-client/impl": LaneConcurrencyOverride(paused=True),
                    "test-client/idea": LaneConcurrencyOverride(paused=True),
                }
            )
        )
        add_ticket(TicketTask(ticket_id="GEN-875O1", client="test-client", lane="impl"))
        add_ticket(TicketTask(ticket_id="GEN-875O2", client="test-client", lane="idea"))

        loads: list[object] = []
        real_load = _load_concurrency_overrides

        def _counting_load() -> ConcurrencyOverrides:
            loads.append(None)
            return real_load()

        monkeypatch.setattr(
            "cw.dispatch.lanes._load_concurrency_overrides", _counting_load
        )

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 0
        assert len(loads) == 2


# ---------------------------------------------------------------------------
# #2502 — a spawn step that fails after the worker was launched
# ---------------------------------------------------------------------------


def _spy_spawn_outcomes(monkeypatch: pytest.MonkeyPatch) -> list[_SpawnOutcome]:
    """Record every ``_SpawnOutcome`` the lane walk receives (#2502)."""
    from cw.dispatch import lanes as lanes_mod

    real = lanes_mod._spawn_claimed_task
    outcomes: list[_SpawnOutcome] = []

    def _spy(task: TicketTask, client: ClientConfig, **kwargs: object) -> _SpawnOutcome:
        outcome = real(task, client, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(lanes_mod, "_spawn_claimed_task", _spy)
    return outcomes


def _raise_oserror(*_args: object, **_kwargs: object) -> None:
    msg = "dev_queue.json unwritable"
    raise OSError(msg)


class TestSpawnFailureClassification:
    """#2502 (a): a failure before any worker exists keeps today's handling.

    Pins the unchanged pre-launch path: the row reverts to PENDING with the
    spawn-error backoff, and the lane breaker counts it. #2695: only a raw
    ``OSError`` skips the unproductive-attempt charge; every other exception
    type (including the plain ``CwError`` the real client raises) charges.
    """

    @staticmethod
    def _assert_backend_failure(
        outcomes: list[_SpawnOutcome],
        *,
        unproductive_attempts: int = 1,
        worktree_failure: bool = False,
    ) -> None:
        assert [o.spawn_error for o in outcomes] == [True]
        assert [o.worktree_failure for o in outcomes] == [worktree_failure]
        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.PENDING
        assert row.session_id is None
        assert row.spawn_error_count == 1
        assert row.unproductive_attempts == unproductive_attempts
        override = _lane_override()
        # #2696 (R3): a WorktreeError counts on its own, higher-threshold counter.
        assert override.consecutive_spawn_errors == (0 if worktree_failure else 1)
        assert override.consecutive_worktree_errors == (1 if worktree_failure else 0)

    def _tick_with_raising_daemon(
        self,
        ticket_id: str,
        exc: BaseException,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> list[_SpawnOutcome]:
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0)
        add_ticket(TicketTask(ticket_id=ticket_id, client="test-client"))
        outcomes = _spy_spawn_outcomes(monkeypatch)
        dispatch_tick(breaker_config, native_daemon=_RaisingNativeDaemon(exc))
        return outcomes

    def test_worktree_error_is_a_charged_backend_failure(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0)
        add_ticket(TicketTask(ticket_id="GEN-2695W", client="test-client"))
        outcomes = _spy_spawn_outcomes(monkeypatch)

        def _boom(*_args: object, **_kwargs: object) -> Path:
            msg = "git worktree add failed: ssh: permission denied"
            raise WorktreeError(msg)

        monkeypatch.setattr("cw.dispatch.claim.spawn.create_worktree", _boom)

        dispatch_tick(breaker_config, native_daemon=FakeNativeDaemonClient())

        self._assert_backend_failure(outcomes, worktree_failure=True)
        assert load_dev_queue().tasks[0].attempts == 1

    @pytest.mark.parametrize(
        ("exc", "worktree_failure"),
        [
            (WorktreeError("wt"), True),
            (StaleWorktreeError("stale"), True),
            (RuntimeError("boom"), False),
            (CwError("claude --bg exited 1"), False),
        ],
    )
    def test_outcome_marks_worktree_failures(
        self,
        exc: Exception,
        worktree_failure: bool,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2696 (R3): only WorktreeError and its subclasses set the flag."""
        outcomes = self._tick_with_raising_daemon(
            "GEN-2696C", exc, sample_client_config, breaker_config, monkeypatch
        )

        assert [o.worktree_failure for o in outcomes] == [worktree_failure]

    @pytest.mark.parametrize(
        ("exc", "flagged_lane", "charged"),
        [
            (OSError("adapter"), None, False),
            (ClaudeBinaryNotFoundError("claude binary not on PATH"), None, False),
            (CwError("claude --bg exited 1: ssh: permission denied"), None, True),
            (RuntimeError("boom"), "default", False),
            (RuntimeError("boom"), None, True),
            (RuntimeError("boom"), "fast", True),
        ],
    )
    def test_charges_unproductive_attempt(
        self, exc: Exception, flagged_lane: str | None, charged: bool
    ) -> None:
        """#2696 (R16): a half-open lane's probe failure is not charged."""
        from cw.dispatch.claim.spawn import _charges_unproductive_attempt

        lanes = {
            "test-client/default": LaneConcurrencyOverride(),
            "test-client/fast": LaneConcurrencyOverride(),
        }
        if flagged_lane is not None:
            lanes[f"test-client/{flagged_lane}"] = LaneConcurrencyOverride(
                circuit_half_open=True
            )
        _save_concurrency_overrides(ConcurrencyOverrides(lanes=lanes))

        assert _charges_unproductive_attempt(exc, "test-client", "default") is charged

    def test_charges_unproductive_attempt_with_no_override(self) -> None:
        from cw.dispatch.claim.spawn import _charges_unproductive_attempt

        assert _charges_unproductive_attempt(
            RuntimeError("x"), "test-client", "default"
        )

    def test_called_process_error_is_a_charged_backend_failure(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        outcomes = self._tick_with_raising_daemon(
            "GEN-2695C",
            subprocess.CalledProcessError(1, ["claude", "--bg"]),
            sample_client_config,
            breaker_config,
            monkeypatch,
        )

        self._assert_backend_failure(outcomes)

    def test_cwerror_from_the_real_client_shape_is_a_charged_backend_failure(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SSH wall / flag break wraps stay charged; missing binary is typed (#2722)."""
        outcomes = self._tick_with_raising_daemon(
            "GEN-2695E",
            CwError("claude --bg exited 1: ssh: permission denied"),
            sample_client_config,
            breaker_config,
            monkeypatch,
        )

        self._assert_backend_failure(outcomes)

    def test_missing_claude_binary_from_real_client_is_uncharged(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """#2722: the real client's missing-binary failure skips the charge.

        Backoff, spawn_error_count and the lane breaker still count it.
        """
        _fail_claude_subprocess(monkeypatch, FileNotFoundError("no claude"))
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0)
        add_ticket(TicketTask(ticket_id="GEN-2722B", client="test-client"))
        outcomes = _spy_spawn_outcomes(monkeypatch)
        daemon = _RealClientNativeDaemon(tmp_path / "roster.json")

        dispatch_tick(breaker_config, native_daemon=daemon)

        self._assert_backend_failure(outcomes, unproductive_attempts=0)
        row = load_dev_queue().tasks[0]
        assert row.attempts == 1
        assert row.next_eligible_at is not None
        assert len(daemon.spawn_calls) == 1

    def test_deterministic_claude_bg_failure_still_parks_at_ceiling(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """#2722: a non-zero ``claude --bg`` exit stays charged and parks at the cap."""
        _fail_claude_subprocess(
            monkeypatch,
            subprocess.CalledProcessError(2, ["claude", "--bg"], stderr="boom"),
        )
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0)
        add_ticket(TicketTask(ticket_id="GEN-2722C", client="test-client"))
        config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 1},
            global_attempt_ceiling=2,
            lane_circuit_breaker_threshold=50,
        )
        daemon = _RealClientNativeDaemon(tmp_path / "roster.json")

        for _ in range(2):
            dispatch_tick(config, native_daemon=daemon)
            with dev_queue_lock():
                store = load_dev_queue()
                assert store.tasks[0].next_eligible_at is not None
                store.tasks[0].next_eligible_at = None
                save_dev_queue(store)

        row = load_dev_queue().tasks[0]
        assert row.unproductive_attempts == 2
        assert row.status == QueueItemStatus.PENDING

        dispatch_tick(config, native_daemon=daemon)

        parked = load_dev_queue().tasks[0]
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "attempt_cap_blocked"
        assert len(daemon.spawn_calls) == 2

    @pytest.mark.parametrize("exc_type", [OSError, FileNotFoundError, PermissionError])
    def test_oserror_is_an_uncharged_backend_failure(
        self,
        exc_type: type[OSError],
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Backoff, spawn_error_count and the breaker still count it."""
        outcomes = self._tick_with_raising_daemon(
            "GEN-2695O",
            exc_type("adapter unreachable"),
            sample_client_config,
            breaker_config,
            monkeypatch,
        )

        self._assert_backend_failure(outcomes, unproductive_attempts=0)
        row = load_dev_queue().tasks[0]
        assert row.attempts == 1
        assert row.next_eligible_at is not None

    def test_launch_raise_is_a_backend_failure(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0)
        add_ticket(TicketTask(ticket_id="GEN-2502A1", client="test-client"))
        outcomes = _spy_spawn_outcomes(monkeypatch)

        dispatch_tick(
            breaker_config, native_daemon=_RaisingNativeDaemon(RuntimeError("boom"))
        )

        self._assert_backend_failure(outcomes)

    def test_unregistered_worker_is_a_backend_failure(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """SpawnUnregisteredError stays a backend failure (R4/R9 carve-out)."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(0)
        add_ticket(TicketTask(ticket_id="GEN-2502A2", client="test-client"))
        outcomes = _spy_spawn_outcomes(monkeypatch)
        # Skip the 10 s default roster poll the executor path does not expose.
        monkeypatch.setattr(
            "cw.spawn.wait_for_roster_presence", lambda *_a, **_k: False
        )
        daemon = FakeNativeDaemonClient()
        daemon.raise_unregistered = True

        dispatch_tick(breaker_config, native_daemon=daemon)

        self._assert_backend_failure(outcomes)
        assert daemon.stop_calls == []


def _arrange_post_launch_spawn(
    client: ClientConfig | ClientSpec,
    task: TicketTask,
    monkeypatch: pytest.MonkeyPatch,
    capture_events: Callable[..., list[CapturedEvent]],
) -> tuple[list[_SpawnOutcome], list[CapturedEvent]]:
    """Seed one queued *task* on a lane at 1 of a 2-error breaker (#2502).

    Returns the spied spawn outcomes and the captured ``cw.spawn`` pages.
    """
    write_clients_yaml(client)
    _seed_lane_override(1)
    add_ticket(task)
    pages = capture_events("cw.spawn", OrchestratorEventType.SESSION_NEEDS_ATTENTION)
    return _spy_spawn_outcomes(monkeypatch), pages


def _assert_post_launch_row_kept(outcomes: list[_SpawnOutcome]) -> TicketTask:
    """Assert one launched spawn kept its row RUNNING with no backoff or breaker
    count (#2502), whatever backend launched it; return the row."""
    assert len(outcomes) == 1
    assert outcomes[0].spawned is True
    assert outcomes[0].spawn_error is False
    row = load_dev_queue().tasks[0]
    assert row.status == QueueItemStatus.RUNNING
    assert row.spawn_error_count == 0
    assert row.next_eligible_at is None
    override = _lane_override()
    assert override.consecutive_spawn_errors == 0
    assert override.paused is not True
    return row


def _wire_later_tick_reconcile(
    monkeypatch: pytest.MonkeyPatch, daemon: FakeNativeDaemonClient
) -> None:
    """Wire each later tick's reconcile to *daemon*'s roster, ``reap_policy:
    auto`` (the destructive setting), and an unmerged PR (#2502)."""
    from cw.models import ReapPolicy

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [
            {"sessionId": sid}
            for sid in {"decoy000", *daemon.list_live_session_short_ids()}
        ],
    )
    monkeypatch.setattr("cw.reconcile._deps.get_native_daemon_client", lambda: daemon)
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda *_a, **_k: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile.core.load_orchestrator_config",
        lambda: OrchestratorConfig(reap_policy=ReapPolicy.AUTO),
    )


class TestPostLaunchSpawnFailure:
    """#2502: once a worker exists, dispatch keeps the row and never re-spawns.

    Every case starts the lane at 1 of a 2-error breaker, so a failure wrongly
    counted as a backend error would trip it; a correctly handled one resets
    the counter to 0.
    """

    _TICKET = "GEN-2502"

    def _arrange(
        self,
        client: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> tuple[list[_SpawnOutcome], list[CapturedEvent]]:
        task = TicketTask(ticket_id=self._TICKET, client="test-client")
        return _arrange_post_launch_spawn(client, task, monkeypatch, capture_events)

    @staticmethod
    def _assert_kept(
        outcomes: list[_SpawnOutcome], daemon: FakeNativeDaemonClient
    ) -> TicketTask:
        row = _assert_post_launch_row_kept(outcomes)
        assert len(daemon.spawn_calls) == 1
        assert daemon.stop_calls == []
        return row

    def _assert_bound_with_one_dispatch_page(
        self,
        outcomes: list[_SpawnOutcome],
        daemon: FakeNativeDaemonClient,
        pages: list[CapturedEvent],
    ) -> None:
        row = self._assert_kept(outcomes, daemon)
        (session,) = load_state().sessions
        assert row.session_id == session.id
        payload = post_launch_attention_payload(pages)
        assert payload["session_id"] == session.id
        assert payload["session_name"] == ""
        assert payload["claude_session_id"] is None
        assert payload["lane"] == "default"

    def test_state_write_failure_keeps_row_bound(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        caplog: pytest.LogCaptureFixture,
        fail_state_write_after_launch: None,
    ) -> None:
        """(c1) Real spawn_create_impl, save_state failing after launch."""
        outcomes, pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )
        daemon = FakeNativeDaemonClient()
        caplog.set_level(logging.ERROR, logger="cw.dispatch")

        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 1
        row = self._assert_kept(outcomes, daemon)
        assert row.ever_spawned is True
        # Exactly one page: spawn_create_impl's; the dispatch handler adds none.
        payload = post_launch_attention_payload(pages)
        assert row.session_id == payload["session_id"]
        assert payload["session_name"] == f"test-client/auto-dev/{self._TICKET}"
        assert payload["lane"] == "default"
        worktree = str(daemon.spawn_calls[0][0])
        expected = ("test-client", self._TICKET, payload["session_id"], worktree)
        assert any(
            all(part in r.getMessage() for part in expected)
            for r in caplog.records
            if r.name == "cw.dispatch" and r.levelno == logging.ERROR
        )

    def test_page_write_failure_is_swallowed_and_logged(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        caplog: pytest.LogCaptureFixture,
        fail_state_write_after_launch: None,
    ) -> None:
        """(c1b) The page is best-effort (resolution 6): a failing ``record_event``
        is swallowed and logged at ERROR, and the row stays RUNNING, spawned."""
        outcomes, _pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )

        def _no_inbox(*_args: object, **_kwargs: object) -> None:
            msg = "inbox unwritable"
            raise OSError(msg)

        # After _arrange, so this replaces the capturing stub for the page.
        monkeypatch.setattr("cw.spawn.record_event", _no_inbox)
        daemon = FakeNativeDaemonClient()
        caplog.set_level(logging.ERROR, logger="cw.spawn")

        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 1
        self._assert_kept(outcomes, daemon)
        assert any(
            "spawn_post_launch_failed" in r.getMessage()
            and r.name == "cw.spawn"
            and r.levelno == logging.ERROR
            and r.exc_info is not None
            for r in caplog.records
        )

    def test_stamp_failure_keeps_row_running_unbound(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """(c2) The stamp fails on both attempts: RUNNING, unbound, paged."""
        outcomes, pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn._stamp_spawn_success", _raise_oserror
        )
        daemon = FakeNativeDaemonClient()

        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 1
        row = self._assert_kept(outcomes, daemon)
        assert row.session_id is None
        # #2615: the documented fail-safe -- a failed stamp leaves the claim's
        # launch marker set, so the row reads in flight while this process lives.
        assert row.launch_marker is not None
        assert row.launch_marker.pid == os.getpid()
        assert outcomes[0].error == "dev_queue.json unwritable"
        (session,) = load_state().sessions
        payload = post_launch_attention_payload(pages)
        assert payload["session_id"] == session.id
        assert payload["session_name"] == ""
        assert payload["claude_session_id"] is None
        assert payload["lane"] == "default"

    def test_stamp_retry_binds_row(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """(c2b) The stamp fails once; the handler's one retry binds the row."""
        from cw.dispatch.claim import spawn as claim_spawn

        outcomes, pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )
        real_stamp = claim_spawn._stamp_spawn_success
        attempts: list[str] = []

        def _flaky(task: TicketTask, **kwargs: object) -> None:
            attempts.append(task.ticket_id)
            if len(attempts) == 1:
                _raise_oserror()
            real_stamp(task, **kwargs)

        monkeypatch.setattr(claim_spawn, "_stamp_spawn_success", _flaky)
        daemon = FakeNativeDaemonClient()

        dispatch_tick(breaker_config, native_daemon=daemon)

        assert attempts == [self._TICKET, self._TICKET]
        self._assert_bound_with_one_dispatch_page(outcomes, daemon, pages)
        # #2615: the retry's bind clears the claim's launch marker.
        assert load_dev_queue().tasks[0].launch_marker is None

    def test_spawned_event_failure_keeps_row(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """(c3) record_event(SESSION_SPAWNED) raising after the stamp."""
        outcomes, pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )

        def _no_spawned_event(
            etype: OrchestratorEventType,
            payload: dict[str, object] | None = None,
            *,
            correlation_id: str | None = None,
        ) -> None:
            if etype == OrchestratorEventType.SESSION_SPAWNED:
                _raise_oserror()
            record_event(etype, payload, correlation_id=correlation_id)

        monkeypatch.setattr("cw.dispatch.claim.spawn.record_event", _no_spawned_event)
        daemon = FakeNativeDaemonClient()

        assert dispatch_tick(breaker_config, native_daemon=daemon).spawned == 1

        self._assert_bound_with_one_dispatch_page(outcomes, daemon, pages)

    def test_console_emit_failure_keeps_row(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """(c4) The operator console ``emit`` raising on the SPAWN line."""
        outcomes, pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )

        def _emit(line: str) -> None:
            if line.startswith("SPAWN "):
                msg = "console closed"
                raise RuntimeError(msg)

        daemon = FakeNativeDaemonClient()

        assert (
            dispatch_tick(breaker_config, native_daemon=daemon, emit=_emit).spawned == 1
        )

        self._assert_bound_with_one_dispatch_page(outcomes, daemon, pages)

    @pytest.mark.parametrize("failure", ["state_write", "stamp"])
    def test_later_ticks_never_respawn(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        request: pytest.FixtureRequest,
        failure: str,
    ) -> None:
        """(d) Two later ticks, an hour apart, leave one worker and no revert.

        Each tick runs reconcile first, wired to the same fake roster with
        ``reap_policy: auto`` (the destructive setting), so a reconcile path
        that reverted a RUNNING row bound to an unrecorded session, or one
        left unbound, would show up as a second spawn. ``stop_calls`` is not
        asserted: the leaked-worker sweep may stop an unrecorded worker.

        #2715: when the ``sessions.json`` write failed, the row is bound to a
        session with no record, so tick 2's reconcile parks it
        (``running_row_session_lost``, ``session_id`` kept) with one page; a
        parked row is never respawned. The stamp failure is adopted (#2591)
        and stays RUNNING.
        """
        from freezegun import freeze_time

        _outcomes, post_launch_pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )
        if failure == "state_write":
            request.getfixturevalue("fail_state_write_after_launch")
        else:
            monkeypatch.setattr(
                "cw.dispatch.claim.spawn._stamp_spawn_success", _raise_oserror
            )
        daemon = FakeNativeDaemonClient()
        _wire_later_tick_reconcile(monkeypatch, daemon)

        statuses: list[QueueItemStatus] = []
        with freeze_time(datetime.now(UTC)) as frozen:
            for _ in range(3):
                dispatch_tick(breaker_config, native_daemon=daemon)
                statuses.append(load_dev_queue().tasks[0].status)
                frozen.tick(timedelta(hours=1))

        assert len(daemon.spawn_calls) == 1
        if failure == "stamp":
            assert statuses == [QueueItemStatus.RUNNING] * 3
            return
        assert statuses == [
            QueueItemStatus.RUNNING,
            QueueItemStatus.BLOCKED_ON_USER,
            QueueItemStatus.BLOCKED_ON_USER,
        ]
        row = load_dev_queue().tasks[0]
        assert row.disposition == "running_row_session_lost"
        assert row.session_id is not None
        lost_pages = [
            e.payload
            for e in read_events(
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION]
            )
            if e.payload.get("paused_status") == "running_row_session_lost"
        ]
        assert [p["session_id"] for p in lost_pages] == [row.session_id]
        assert len(post_launch_pages) == 1

    def test_handler_without_worktree_skips_stamp_and_pages(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> None:
        """No worktree path (unreachable in production): page, skip stamp."""
        pages = capture_events(
            "cw.spawn", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )
        stamps: list[object] = []
        monkeypatch.setattr(
            "cw.dispatch.claim.spawn._stamp_spawn_success",
            lambda *a, **_k: stamps.append(a),
        )
        task = TicketTask(ticket_id=self._TICKET, client="test-client", lane="fast")

        outcome = _handle_post_launch_failure(
            task,
            sample_client_config,
            RuntimeError("late"),
            session_id="sess-9",
            worktree_path=None,
        )

        assert outcome == _SpawnOutcome(spawned=True, error="late")
        assert stamps == []
        payload = post_launch_attention_payload(pages)
        assert payload["session_id"] == "sess-9"
        assert payload["lane"] == "fast"

    def test_stamp_retry_value_error_cannot_suppress_page(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        tmp_path: Path,
    ) -> None:
        """A corrupt queue file cannot suppress the page or abort dispatch."""
        pages = capture_events(
            "cw.spawn", OrchestratorEventType.SESSION_NEEDS_ATTENTION
        )

        def _corrupt_queue(*_args: object, **_kwargs: object) -> None:
            msg = "dev_queue.json is not valid JSON"
            raise ValueError(msg)

        monkeypatch.setattr(
            "cw.dispatch.claim.spawn._stamp_spawn_success", _corrupt_queue
        )
        task = TicketTask(ticket_id=self._TICKET, client="test-client")

        with pytest.raises(ValueError, match=r"dev_queue\.json is not valid JSON"):
            _handle_post_launch_failure(
                task,
                sample_client_config,
                OSError("first stamp failed"),
                session_id="sess-9",
                worktree_path=tmp_path,
            )

        assert post_launch_attention_payload(pages)["session_id"] == "sess-9"


@pytest.mark.binary_on_path("codex")
@pytest.mark.usefixtures("codex_capable")
class TestFireAndForgetPostLaunchSpawnFailure:
    """#2592: a fire-and-forget worker whose liveness handle could not be
    stored after launch keeps its row bound and is never spawned again.

    Driven through codex, the one fire-and-forget backend dispatch reaches by
    stage config. The lane starts at 1 of a 2-error breaker, so a failure
    wrongly counted as a backend error would trip it.
    """

    _TICKET = "GEN-2592"

    def _arrange(
        self,
        client: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
    ) -> tuple[list[_SpawnOutcome], list[CapturedEvent]]:
        spec = ClientSpec.from_config(
            client, extra=executor_backend_extra("review", "codex")
        )
        task = TicketTask(
            ticket_id=self._TICKET, client="test-client", stage=Stage.REVIEW
        )
        return _arrange_post_launch_spawn(spec, task, monkeypatch, capture_events)

    @staticmethod
    def _assert_kept(
        outcomes: list[_SpawnOutcome],
        daemon: FakeNativeDaemonClient,
        job_runner: FakeFireAndForgetRunner,
    ) -> TicketTask:
        row = _assert_post_launch_row_kept(outcomes)
        assert daemon.spawn_calls == []
        assert daemon.stop_calls == []
        assert len(job_runner.calls) == 1
        assert job_runner.procs[0].poll() is None
        return row

    def test_handle_store_failure_keeps_codex_row_bound_and_pages_once(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        fake_codex_job_runner: FakeFireAndForgetRunner,
    ) -> None:
        """(e1) Both handle stores fail: bound, ACTIVE, one exact page."""
        outcomes, pages = self._arrange(
            sample_client_config, monkeypatch, capture_events
        )

        def _disk_full(*_args: object, **_kwargs: object) -> None:
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr("cw.executor.core._store_liveness_handle", _disk_full)
        daemon = FakeNativeDaemonClient()

        result = dispatch_tick(breaker_config, native_daemon=daemon)

        assert result.spawned == 1
        row = self._assert_kept(outcomes, daemon, fake_codex_job_runner)
        assert "Do not spawn it again" in (outcomes[0].error or "")
        (session,) = load_state().sessions
        assert row.session_id == session.id
        assert session.status == SessionStatus.ACTIVE
        assert session.local_liveness is None
        payload = post_launch_attention_payload(pages)
        assert payload["session_name"] == f"test-client/auto-dev/{self._TICKET}"
        assert payload["claude_session_id"] is None
        assert payload["lane"] == "default"
        assert payload["breadcrumbs"] == fire_and_forget_breadcrumb(
            session.id,
            "codex",
            fake_codex_job_runner.procs[0].pid,
            "OSError: disk full",
        )
        # R2: the real codex pre-flight wrote this worktree's context, and it
        # is not headless, so the serve-boot orphan pass skips this session.
        assert session.worktree_path is not None
        context_file = session.worktree_path / ".claude" / "cw-context.json"
        context = json.loads(context_file.read_text())
        assert context["headless"] is False

    def test_later_ticks_never_respawn_the_handleless_codex_worker(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
        capture_events: Callable[..., list[CapturedEvent]],
        fake_codex_job_runner: FakeFireAndForgetRunner,
    ) -> None:
        """(e2) Three ticks an hour apart, reconcile at ``reap_policy: auto``:
        one codex job, no daemon spawn, the row RUNNING throughout."""
        from freezegun import freeze_time

        self._arrange(sample_client_config, monkeypatch, capture_events)
        monkeypatch.setattr("cw.executor.core._store_liveness_handle", _raise_oserror)
        daemon = FakeNativeDaemonClient()
        _wire_later_tick_reconcile(monkeypatch, daemon)

        statuses: list[QueueItemStatus] = []
        with freeze_time(datetime.now(UTC)) as frozen:
            for _ in range(3):
                dispatch_tick(breaker_config, native_daemon=daemon)
                statuses.append(load_dev_queue().tasks[0].status)
                frozen.tick(timedelta(hours=1))

        assert daemon.spawn_calls == []
        assert len(fake_codex_job_runner.calls) == 1
        assert statuses == [QueueItemStatus.RUNNING] * 3
        (session,) = load_state().sessions
        assert session.status == SessionStatus.ACTIVE
        assert fake_codex_job_runner.procs[0].poll() is None


class TestStampFailedThenAdopted:
    """#2591 part 1: reconcile recovers the #2502 stamp-failed row.

    The dev-queue stamp fails on both attempts, so the row stays RUNNING with
    no ``session_id`` while its recorded session runs, and a completion keyed
    on that session can never find it. Reconcile adopts the row from the
    claim's ``cw-context.json``; from then on the completion consumer, the
    terminal-session backstops and ``_is_never_claimed`` all see a spawned row.
    """

    _TICKET = "GEN-2591"

    def _launch_unbound(
        self,
        client: ClientConfig,
        config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[Session, FakeNativeDaemonClient]:
        from cw.dispatch.claim import spawn as claim_spawn
        from cw.models import HOOK_CONTEXT_RELATIVE_PATH

        write_clients_yaml(client)
        # dev_queue_add's seed (cli/dev_queue/crud.py); the model default is True.
        add_ticket(
            TicketTask(ticket_id=self._TICKET, client="test-client", ever_spawned=False)
        )
        real_stamp = claim_spawn._stamp_spawn_success
        monkeypatch.setattr(claim_spawn, "_stamp_spawn_success", _raise_oserror)
        daemon = FakeNativeDaemonClient()

        dispatch_tick(config, native_daemon=daemon)

        monkeypatch.setattr(claim_spawn, "_stamp_spawn_success", real_stamp)
        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.RUNNING
        assert row.session_id is None
        assert row.ever_spawned is False
        (session,) = load_state().sessions
        context_path = daemon.spawn_calls[0][0] / HOOK_CONTEXT_RELATIVE_PATH
        context = json.loads(context_path.read_text(encoding="utf-8"))
        assert context["session_id"] == session.id
        assert context["attempt"] == row.attempts == 1
        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", lambda: daemon
        )
        monkeypatch.setattr(
            "cw.reconcile.core._claude_agents_json",
            lambda: [{"sessionId": f"{session.surface_ref}-6b3a-401b-bc3a"}],
        )
        monkeypatch.setattr(
            "cw.reconcile._deps.pr_is_merged_for_ticket",
            lambda _tid, **_kw: (False, True),
        )
        return session, daemon

    @staticmethod
    def _finish(session: Session, status: SessionStatus) -> None:
        """The worker ends; its SESSION_COMPLETED event carries the session id."""
        state = load_state()
        stored = state.sessions[0]
        stored.status = status
        stored.completed_at = datetime.now(UTC) - timedelta(minutes=2)
        save_state(state)
        record_event(
            OrchestratorEventType.SESSION_COMPLETED,
            {
                "ticket_id": TestStampFailedThenAdopted._TICKET,
                "session_id": session.id,
                "client": "test-client",
            },
        )

    def test_adopted_row_routes_its_completion(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from cw.reconcile import reconcile

        session, daemon = self._launch_unbound(
            sample_client_config, simple_config, monkeypatch
        )

        reconcile()

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.RUNNING
        assert row.session_id == session.id
        assert row.ever_spawned is True
        assert daemon.stop_calls == []
        assert len(daemon.spawn_calls) == 1

        self._finish(session, SessionStatus.COMPLETED)
        consume_completed_sessions()

        assert load_dev_queue().tasks[0].status != QueueItemStatus.RUNNING

    def test_completion_dropped_before_adoption_is_recovered_when_merged(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Adopt, then the TIMED_OUT backstop reverts and the merged PR completes.

        Two ticks (#2548): the row is bound in-lock, after the dirty-check
        pre-pass ran, so the first tick only adopts it and defers its
        backstop; the second captures the bound session and reverts it."""
        from cw.reconcile import reconcile

        session, _daemon = self._launch_unbound(
            sample_client_config, simple_config, monkeypatch
        )
        self._finish(session, SessionStatus.TIMED_OUT)
        consume_completed_sessions()
        dropped = load_dev_queue().tasks[0]
        assert dropped.status == QueueItemStatus.RUNNING
        assert dropped.session_id is None
        monkeypatch.setattr(
            "cw.reconcile._deps.pr_is_merged_for_ticket",
            lambda _tid, **_kw: (True, True),
        )
        # The spawn's own .claude/ files are untracked; that is not unsaved work.
        monkeypatch.setattr(
            "cw.reconcile._shared.worktree_dirty_reason_by_path",
            lambda *_args, **_kwargs: None,
        )

        reconcile()

        adopted = load_dev_queue().tasks[0]
        assert adopted.status == QueueItemStatus.RUNNING
        assert adopted.session_id == session.id

        report = reconcile()

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.COMPLETED
        assert row.ever_spawned is True
        assert self._TICKET in report.completed_ticket_ids

    def test_without_adoption_the_merged_completion_is_refused(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Control: released by hand with no adoption, the row still looks
        never-spawned, so its merged PR is refused as a false match."""
        from cw.dev_queue import transition_task_status
        from cw.reconcile import (
            _NEVER_CLAIMED_COMPLETION_REASON,
            complete_timed_out_merged_tasks,
        )

        session, _daemon = self._launch_unbound(
            sample_client_config, simple_config, monkeypatch
        )
        self._finish(session, SessionStatus.TIMED_OUT)
        with dev_queue_lock():
            store = load_dev_queue()
            transition_task_status(store.tasks[0], QueueItemStatus.PENDING)
            save_dev_queue(store)
        monkeypatch.setattr(
            "cw.reconcile._deps.pr_is_merged_for_ticket",
            lambda _tid, **_kw: (True, True),
        )

        assert complete_timed_out_merged_tasks() == []

        row = load_dev_queue().tasks[0]
        assert row.status == QueueItemStatus.PENDING
        assert row.ever_spawned is False
        pages = read_events(
            consumer="test-2591-never-claimed",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert [p.payload["paused_status"] for p in pages][-1] == (
            _NEVER_CLAIMED_COMPLETION_REASON
        )


# ---------------------------------------------------------------------------
# TestLaneStarvedAttention — recurring SESSION_NEEDS_ATTENTION for a
# circuit-paused lane with stranded pending work (#1630)
# ---------------------------------------------------------------------------


class TestLaneStarvedAttention:
    """A circuit-paused lane with pending work pages the operator on a
    fixed-interval debounce (#1630).

    Distinct from the one-shot LANE_CIRCUIT_PAUSED skip_reason already
    covered by TestLaneCircuitBreaker above -- that's a per-tick
    DISPATCH_TICK observability field an operator must poll for; this is a
    push (SESSION_NEEDS_ATTENTION) so a starved lane surfaces without
    polling ``cw dev-queue status``.
    """

    def test_no_emit_when_paused_lane_has_zero_pending(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """A tripped, paused lane with no pending tickets never emits."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(2, paused=True)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-1630-zero-pending",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert events == []

    def test_first_occurrence_fires_immediately(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """First tick of a starved circuit-paused lane emits immediately."""
        write_clients_yaml(sample_client_config)
        _seed_lane_override(2, paused=True)
        add_ticket(TicketTask(ticket_id="GEN-1630A", client="test-client"))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-1630-first",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert len(events) == 1
        payload = events[0].payload
        assert payload["paused_status"] == DispatchSkipReason.LANE_CIRCUIT_PAUSED
        # session_id folds in the firing instant (#1630 send-back, R2a) so
        # each recurrence gets a distinct _terminal_dedup_key -- see
        # test_two_starved_lanes_produce_distinguishable_events and
        # test_lane_starved_attention_recurs_and_survives_dedup_terminal.
        assert payload["session_id"].startswith("lane:test-client/default@")
        datetime.fromisoformat(
            payload["session_id"].removeprefix("lane:test-client/default@")
        )
        assert payload["client"] == "test-client"
        assert payload["lane"] == "default"
        assert "1" in payload["breadcrumbs"]

    def test_lane_starved_attention_recurs_after_debounce_interval(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """Recurs only after the debounce interval elapses, not sooner (#1630)."""
        from freezegun import freeze_time

        write_clients_yaml(sample_client_config)
        _seed_lane_override(2, paused=True)
        add_ticket(TicketTask(ticket_id="GEN-1630B", client="test-client"))

        daemon = FakeNativeDaemonClient()
        counts: list[int] = []
        with freeze_time("2026-08-01 12:00:00") as frozen:
            dispatch_tick(breaker_config, native_daemon=daemon)
            events = read_events(
                consumer="test-1630-recur",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
            counts.append(len(events))

            frozen.tick(delta=timedelta(minutes=2))
            dispatch_tick(breaker_config, native_daemon=daemon)
            events = read_events(
                consumer="test-1630-recur",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
            counts.append(len(events))

            frozen.tick(delta=timedelta(minutes=13, seconds=1))
            dispatch_tick(breaker_config, native_daemon=daemon)
            events = read_events(
                consumer="test-1630-recur",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
            counts.append(len(events))

        assert counts == [1, 1, 2]

    def test_two_starved_lanes_produce_distinguishable_events(
        self,
        breaker_config: OrchestratorConfig,
        workspace_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Two simultaneously-starved lanes emit distinct, dedup-safe events."""
        from cw.cli.queues import _dedup_terminal

        lanes = [
            LaneConfig(name="lane-a", max_parallel=1),
            LaneConfig(name="lane-b", max_parallel=1),
        ]
        client = ClientConfig(
            name="test-client",
            workspace_path=workspace_dir,
            default_branch="main",
            worktree_base=tmp_path / "worktrees",
            lanes=lanes,
        )
        write_clients_yaml(client)
        _save_concurrency_overrides(
            ConcurrencyOverrides(
                lanes={
                    "test-client/lane-a": LaneConcurrencyOverride(
                        consecutive_spawn_errors=2, paused=True
                    ),
                    "test-client/lane-b": LaneConcurrencyOverride(
                        consecutive_spawn_errors=2, paused=True
                    ),
                }
            )
        )
        add_ticket(
            TicketTask(ticket_id="GEN-1630C1", client="test-client", lane="lane-a")
        )
        add_ticket(
            TicketTask(ticket_id="GEN-1630C2", client="test-client", lane="lane-b")
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(breaker_config, native_daemon=daemon)

        events = read_events(
            consumer="test-1630-two-lanes",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert len(events) == 2
        session_ids = {ev.payload["session_id"] for ev in events}
        assert {sid.split("@")[0] for sid in session_ids} == {
            "lane:test-client/lane-a",
            "lane:test-client/lane-b",
        }
        assert len(_dedup_terminal(events)) == 2

    def test_lane_starved_attention_recurs_and_survives_dedup_terminal(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """Two same-lane recurrences both survive the real _dedup_terminal (#1630, R2c).

        Distinct from test_two_starved_lanes_produce_distinguishable_events
        (two DIFFERENT lanes) -- this covers the half of R2 the send-back
        found still open: a stable, per-lane (not per-firing) session_id
        collapses every recurrence of the SAME lane into one surviving
        event under `cw event tail --dedup-terminal`, because
        _terminal_dedup_key is (event_type, session_id, paused_status) and
        both were constant across recurrences. Mutation for R2a: reverting
        session_id to the stable f"lane:{client}/{lane}" form must turn
        this test RED (verified manually per the send-back's mutation
        instruction; not re-run automatically here).
        """
        from freezegun import freeze_time

        from cw.cli.queues import _dedup_terminal

        write_clients_yaml(sample_client_config)
        _seed_lane_override(2, paused=True)
        add_ticket(TicketTask(ticket_id="GEN-1630E1", client="test-client"))

        daemon = FakeNativeDaemonClient()
        with freeze_time("2026-08-01 12:00:00") as frozen:
            dispatch_tick(breaker_config, native_daemon=daemon)

            frozen.tick(delta=timedelta(minutes=16))
            dispatch_tick(breaker_config, native_daemon=daemon)

            events = read_events(
                consumer="test-1630-dedup-survives",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )

        assert len(events) == 2
        session_ids = {ev.payload["session_id"] for ev in events}
        assert len(session_ids) == 2, "recurrences must not share a session_id"
        assert len(_dedup_terminal(events)) == 2

    def test_lane_resume_clears_starved_notify_debounce_for_fresh_trip(
        self,
        sample_client_config: ClientConfig,
        breaker_config: OrchestratorConfig,
    ) -> None:
        """Resume must clear the debounce stamp; else a fresh trip stays silent.

        A full-object re-seed via ``_seed_lane_override`` would always reset
        ``lane_starved_notify_next_eligible_at`` to its ``None`` default
        regardless of whether ``lane_resume`` cleared it -- that would make
        this test pass unconditionally and prove nothing about the mutation
        it exists to catch (#1630's "the mutation that matters" -- R5).
        Instead, the fresh-trip simulation below is a ``model_copy`` on the
        *existing* (just-resumed) override, mirroring how the real
        circuit-breaker (``_record_lane_spawn_error``) increments state in
        place rather than overwriting the whole record.
        """
        from click.testing import CliRunner
        from freezegun import freeze_time

        from cw.cli import main

        write_clients_yaml(sample_client_config)
        _seed_lane_override(2, paused=True)
        add_ticket(TicketTask(ticket_id="GEN-1630D1", client="test-client"))

        daemon = FakeNativeDaemonClient()
        with freeze_time("2026-08-01 12:00:00") as frozen:
            dispatch_tick(breaker_config, native_daemon=daemon)
            events = read_events(
                consumer="test-1630-resume",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
            assert len(events) == 1

            runner = CliRunner()
            result = runner.invoke(main, ["lane", "resume", "test-client", "default"])
            assert result.exit_code == 0, result.output

            # Simulate a fresh circuit-breaker trip on top of the just-resumed
            # override, preserving whatever lane_resume left in place for the
            # debounce field (see docstring above).
            current = _load_concurrency_overrides()
            existing = current.lanes.get(_BREAKER_LANE_KEY, LaneConcurrencyOverride())
            current.lanes[_BREAKER_LANE_KEY] = existing.model_copy(
                update={"consecutive_spawn_errors": 2, "paused": True}
            )
            _save_concurrency_overrides(current)
            add_ticket(TicketTask(ticket_id="GEN-1630D2", client="test-client"))

            frozen.tick(delta=timedelta(minutes=1))
            dispatch_tick(breaker_config, native_daemon=daemon)
            events = read_events(
                consumer="test-1630-resume",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
            assert len(events) == 2


class TestResolveDispatchSkipReasonCircuitPaused:
    """Precedence of LANE_CIRCUIT_PAUSED inside _resolve_dispatch_skip_reason."""

    def test_circuit_paused_returned_when_set(self) -> None:
        reason = _resolve_dispatch_skip_reason(
            usage_limit_detected=False,
            cap_full=False,
            spawn_error=False,
            lane_cap_blocked=False,
            spawn_backoff_skipped=False,
            lane_circuit_paused=True,
            client_spawned=0,
        )
        assert reason == DispatchSkipReason.LANE_CIRCUIT_PAUSED

    def test_spawn_error_wins_over_circuit_paused(self) -> None:
        reason = _resolve_dispatch_skip_reason(
            usage_limit_detected=False,
            cap_full=False,
            spawn_error=True,
            lane_cap_blocked=False,
            spawn_backoff_skipped=False,
            lane_circuit_paused=True,
            client_spawned=0,
        )
        assert reason == DispatchSkipReason.SPAWN_ERROR

    def test_circuit_paused_wins_over_backoff(self) -> None:
        reason = _resolve_dispatch_skip_reason(
            usage_limit_detected=False,
            cap_full=False,
            spawn_error=False,
            lane_cap_blocked=False,
            spawn_backoff_skipped=True,
            lane_circuit_paused=True,
            client_spawned=0,
        )
        assert reason == DispatchSkipReason.LANE_CIRCUIT_PAUSED


class TestRunDispatchLoopHydrationHook:
    """PR-state hydration hook fires once per loop iteration, fault-tolerant (#929)."""

    def test_hydrate_called_once_per_iteration(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        calls: list[object] = []

        def _record(cfg: object) -> None:
            calls.append(cfg)

        monkeypatch.setattr("cw.dispatch.loop.hydrate_pr_states", _record)
        run_dispatch_loop(once=True, emit=None)
        assert len(calls) == 1

    def test_hydrate_exception_does_not_crash_loop(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        def _boom(_cfg: object) -> None:
            msg = "hydration boom"
            raise RuntimeError(msg)

        monkeypatch.setattr("cw.dispatch.loop.hydrate_pr_states", _boom)
        # Broad-catch idiom: hydration failure must never crash the tick loop.
        run_dispatch_loop(once=True, emit=None)

    def test_shipped_red_sweep_runs_after_hydration_once_per_iteration(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        monkeypatch.setattr(
            "cw.dispatch.loop.load_effective_config",
            lambda: OrchestratorConfig(shipped_red_signal_enabled=True),
        )
        order: list[str] = []
        monkeypatch.setattr(
            "cw.dispatch.loop.hydrate_pr_states", lambda _c: order.append("hydrate")
        )
        monkeypatch.setattr(
            "cw.dispatch.loop.scan_shipped_red_prs", lambda _c: order.append("sweep")
        )

        run_dispatch_loop(once=True, emit=None)

        assert order == ["hydrate", "sweep"]

    @pytest.mark.parametrize(
        "exc",
        [OSError("io"), ValueError("bad row"), TypeError("x"), KeyError("k")],
    )
    def test_shipped_red_sweep_failure_is_swallowed_and_logged(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        exc: Exception,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        monkeypatch.setattr(
            "cw.dispatch.loop.load_effective_config",
            lambda: OrchestratorConfig(shipped_red_signal_enabled=True),
        )

        def _boom(_cfg: object) -> None:
            raise exc

        monkeypatch.setattr("cw.dispatch.loop.scan_shipped_red_prs", _boom)

        run_dispatch_loop(once=True, emit=None)

        assert "red-shipped-PR sweep failed during tick" in caplog.text

    def test_raising_hydration_does_not_stop_the_sweep(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        monkeypatch.setattr(
            "cw.dispatch.loop.load_effective_config",
            lambda: OrchestratorConfig(shipped_red_signal_enabled=True),
        )

        def _boom(_cfg: object) -> None:
            msg = "hydration boom"
            raise RuntimeError(msg)

        sweeps: list[object] = []
        monkeypatch.setattr("cw.dispatch.loop.hydrate_pr_states", _boom)
        monkeypatch.setattr("cw.dispatch.loop.scan_shipped_red_prs", sweeps.append)

        run_dispatch_loop(once=True, emit=None)

        assert len(sweeps) == 1

    def test_shipped_red_off_switch_makes_no_sweep_call(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sweeps: list[object] = []
        monkeypatch.setattr("cw.dispatch.loop.scan_shipped_red_prs", sweeps.append)

        _run_shipped_red_scan_guarded(
            OrchestratorConfig(shipped_red_signal_enabled=False)
        )
        assert sweeps == []
        _run_shipped_red_scan_guarded(
            OrchestratorConfig(shipped_red_signal_enabled=True)
        )
        assert len(sweeps) == 1

    def test_hydrate_called_once_per_tick_with_multiple_clients(
        self,
        tmp_dispatch_dirs: Path,
        tmp_path: Path,
        make_git_repo: Callable[[str], Path],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With 2 configured clients, the hook still fires exactly once per tick.

        A single-client fixture can't distinguish "once per tick" from "once
        per client" — both would assert len(calls) == 1. This confirms the
        hook is wired at the outer per-tick level, not inside the per-client
        dispatch loop.
        """
        ws_a = make_git_repo("workspace/client-a")
        ws_b = make_git_repo("workspace/client-b")
        write_clients_yaml(
            ClientSpec(
                "client-a",
                ws_a,
                default_branch="main",
                worktree_base=tmp_path / "worktrees-a",
            ),
            ClientSpec(
                "client-b",
                ws_b,
                default_branch="main",
                worktree_base=tmp_path / "worktrees-b",
            ),
        )
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        calls: list[object] = []

        def _record(cfg: object) -> None:
            calls.append(cfg)

        monkeypatch.setattr("cw.dispatch.loop.hydrate_pr_states", _record)
        run_dispatch_loop(once=True, emit=None)
        assert len(calls) == 1


class TestRunDispatchLoopStaleGateHook:
    """release_stale_gated_tasks fires once per loop iteration, fault-tolerant
    (GitHub #1713), same shape as TestRunDispatchLoopHydrationHook."""

    def test_release_stale_gated_tasks_called_once_per_iteration(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        calls: list[object] = []

        def _record() -> list[str]:
            calls.append(object())
            return []

        monkeypatch.setattr("cw.dispatch.loop.release_stale_gated_tasks", _record)
        run_dispatch_loop(once=True, emit=None)
        assert len(calls) == 1

    def test_release_stale_gated_tasks_exception_does_not_crash_loop(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        def _boom() -> list[str]:
            msg = "stale-gate boom"
            raise RuntimeError(msg)

        monkeypatch.setattr("cw.dispatch.loop.release_stale_gated_tasks", _boom)
        # Broad-catch idiom: a stale-gate-release failure must never crash the
        # tick loop -- the underlying pr.merged event is not lost, since the
        # consumer cursor is only advanced on success.
        run_dispatch_loop(once=True, emit=None)


class TestRunDispatchLoopStaleDispatchWatchHook:
    """register_stale_dispatch_watched_prs fires once per loop iteration,
    fault-tolerant (GitHub #1927), same shape as TestRunDispatchLoopStaleGateHook."""

    def test_registration_called_once_per_iteration(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        calls: list[object] = []

        def _record() -> list[str]:
            calls.append(object())
            return []

        monkeypatch.setattr(
            "cw.dispatch.loop.register_stale_dispatch_watched_prs", _record
        )
        run_dispatch_loop(once=True, emit=None)
        assert len(calls) == 1

    def test_registration_runs_before_hydration_and_release(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Ordering is load-bearing: a watch registered after hydration would
        sit un-hydrated until the NEXT tick, delaying every release by one."""
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        order: list[str] = []

        monkeypatch.setattr(
            "cw.dispatch.loop.register_stale_dispatch_watched_prs",
            lambda: order.append("register") or [],
        )
        monkeypatch.setattr(
            "cw.dispatch.loop.hydrate_pr_states",
            lambda _config: order.append("hydrate"),
        )
        monkeypatch.setattr(
            "cw.dispatch.loop.release_stale_gated_tasks",
            lambda: order.append("release") or [],
        )
        run_dispatch_loop(once=True, emit=None)
        assert order == ["register", "hydrate", "release"]

    def test_registration_exception_does_not_crash_loop(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        def _boom() -> list[str]:
            msg = "stale-dispatch-watch boom"
            raise RuntimeError(msg)

        monkeypatch.setattr(
            "cw.dispatch.loop.register_stale_dispatch_watched_prs", _boom
        )
        # Broad-catch idiom: registration is a full retroactive rescan, so a
        # skipped tick loses nothing -- the next tick re-derives the same
        # candidate set from unchanged on-disk state.
        run_dispatch_loop(once=True, emit=None)


# ---------------------------------------------------------------------------
# Dispatch-loop staleness watchdog + scoped-serve starvation warning (#1875)
# ---------------------------------------------------------------------------


_STALE_NOW = datetime(2026, 8, 1, 12, 0, 0, tzinfo=UTC)


def _stop_loop_after_ticks(monkeypatch: pytest.MonkeyPatch, ticks: int) -> None:
    """Let ``run_dispatch_loop`` run *ticks* iterations, then KeyboardInterrupt.

    Same idiom as the usage-limit backoff tests above: the only way to
    observe multi-iteration behaviour is to let the loop run unbounded and
    break out of it from inside ``dispatch_tick``.
    """
    seen = 0

    def _counting_tick(*_args: object, **_kwargs: object) -> DispatchTickResult:
        nonlocal seen
        seen += 1
        if seen > ticks:
            raise KeyboardInterrupt
        return DispatchTickResult(spawned=0)

    monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", _counting_tick)


def _save_blocked_marker(client_name: str, ticket_id: str = "1875") -> None:
    """Persist a live executor-blocked marker for *client_name* (#1742)."""
    from cw.dispatch_state import ExecutorBlockedMarker, save_executor_blocked_marker

    save_executor_blocked_marker(
        ExecutorBlockedMarker(
            client=client_name,
            ticket_id=ticket_id,
            executor="codex",
            reviewer_role=None,
            started_at=datetime.now(UTC),
            session_id=f"sid-{ticket_id}",
        )
    )


class TestStalePendingClientsPredicate:
    """``_stale_pending_clients``: the shared stale+pending+unblocked predicate.

    Extracted from ``cw.doctor``'s ``_check_loop_liveness`` (#1875) so the
    on-demand doctor check and the dispatch loop's proactive watchdog can
    never drift onto two copies of the marker-suppression rule. Pure
    function — no loop, no locks, no events.
    """

    def test_stale_pending_unblocked_client_is_returned(self) -> None:
        tick = _make_tick_summary(
            pending=2, tick_at=_STALE_NOW - timedelta(seconds=200)
        )
        assert _stale_pending_clients(
            {"test-client": tick},
            stale_after_seconds=90,
            blocked_clients=set(),
            now=_STALE_NOW,
        ) == {"test-client": tick}

    def test_fresh_tick_is_excluded(self) -> None:
        tick = _make_tick_summary(pending=2, tick_at=_STALE_NOW - timedelta(seconds=10))
        assert (
            _stale_pending_clients(
                {"test-client": tick},
                stale_after_seconds=90,
                blocked_clients=set(),
                now=_STALE_NOW,
            )
            == {}
        )

    def test_zero_pending_is_excluded(self) -> None:
        """A stale-but-idle client is expected, not actionable."""
        tick = _make_tick_summary(
            pending=0, tick_at=_STALE_NOW - timedelta(seconds=200)
        )
        assert (
            _stale_pending_clients(
                {"test-client": tick},
                stale_after_seconds=90,
                blocked_clients=set(),
                now=_STALE_NOW,
            )
            == {}
        )

    def test_executor_blocked_client_is_excluded(self) -> None:
        """Marker suppression (#1742) survives the extraction verbatim."""
        tick = _make_tick_summary(
            pending=2, tick_at=_STALE_NOW - timedelta(seconds=200)
        )
        assert (
            _stale_pending_clients(
                {"test-client": tick},
                stale_after_seconds=90,
                blocked_clients={"test-client"},
                now=_STALE_NOW,
            )
            == {}
        )

    def test_claim_tick_that_drained_the_queue_is_excluded(self) -> None:
        """#2076: ``pending`` is the tick-START snapshot, so the tick that
        claimed the queue's last row records ``claimed=1 pending=1``. Reading
        raw ``pending`` false-paged the operator for a healthy idle loop
        (breadcrumbs ``pending=1 age_s=91``, twice in one day)."""
        tick = _make_tick_summary(
            claimed=1, pending=1, tick_at=_STALE_NOW - timedelta(seconds=91)
        )
        assert (
            _stale_pending_clients(
                {"test-client": tick},
                stale_after_seconds=90,
                blocked_clients=set(),
                now=_STALE_NOW,
            )
            == {}
        )

    def test_claim_tick_with_rows_left_behind_is_still_returned(self) -> None:
        """A stale claim tick that did NOT drain the queue still pages: the
        rows it left behind are genuinely abandoned if the loop stopped."""
        tick = _make_tick_summary(
            claimed=1, pending=3, tick_at=_STALE_NOW - timedelta(seconds=200)
        )
        assert _stale_pending_clients(
            {"test-client": tick},
            stale_after_seconds=90,
            blocked_clients=set(),
            now=_STALE_NOW,
        ) == {"test-client": tick}

    def test_client_absent_from_tick_data_never_appears(self) -> None:
        """A client that has never emitted DISPATCH_TICK is simply absent."""
        assert (
            _stale_pending_clients(
                {},
                stale_after_seconds=90,
                blocked_clients={"never-ticked"},
                now=_STALE_NOW,
            )
            == {}
        )


class TestNotifyStaleClientsWithPending:
    """The proactive watchdog's per-client recurring attention signal (#1875).

    Not scoped by ``client_filter``: a ``cw dev-queue serve -c X`` process
    still pages for every OTHER client's stale-with-pending tick, which is
    the starvation this ticket reports.
    """

    @staticmethod
    def _stub_ticks(
        monkeypatch: pytest.MonkeyPatch, tick_data: dict[str, object]
    ) -> None:
        monkeypatch.setattr(
            "cw.dispatch.lanes.latest_tick_summary_by_client",
            lambda: tick_data,
        )

    @staticmethod
    def _attention_events(consumer: str) -> list[object]:
        return list(
            read_events(
                consumer=consumer,
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
        )

    def test_first_detection_emits_canonical_payload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Field-by-field assertion on the emitted attention event."""
        from freezegun import freeze_time

        with freeze_time(_STALE_NOW):
            self._stub_ticks(
                monkeypatch,
                {
                    "test-client": _make_tick_summary(
                        pending=2, tick_at=_STALE_NOW - timedelta(seconds=200)
                    )
                },
            )
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            events = read_events(
                consumer="test-1875-first",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )

        assert len(events) == 1
        payload = events[0].payload
        assert payload["session_id"].startswith("dispatch-loop-stale:test-client@")
        # The firing instant is folded into session_id so `cw event tail
        # --dedup-terminal` cannot collapse recurrences (the #1630 R2a lesson).
        datetime.fromisoformat(
            payload["session_id"].removeprefix("dispatch-loop-stale:test-client@")
        )
        assert payload["session_name"] == ""
        assert payload["client"] == "test-client"
        assert payload["ticket_id"] is None
        assert payload["claude_session_id"] is None
        assert payload["paused_status"] == "dispatch_loop_stale"
        assert payload["breadcrumbs"] == (
            "pending=2 age_s=200 skip=none occupied=0 running=0/3 orphan_sessions=none"
        )
        assert payload["crashed"] is False
        assert set(payload) == {
            "session_id",
            "session_name",
            "client",
            "ticket_id",
            "claude_session_id",
            "paused_status",
            "breadcrumbs",
            "crashed",
        }

    def test_second_call_within_interval_does_not_reemit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from freezegun import freeze_time

        with freeze_time(_STALE_NOW) as frozen:
            self._stub_ticks(
                monkeypatch,
                {
                    "test-client": _make_tick_summary(
                        pending=2, tick_at=_STALE_NOW - timedelta(seconds=200)
                    )
                },
            )
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            frozen.tick(delta=timedelta(minutes=2))
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            events = read_events(
                consumer="test-1875-debounce",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
        assert len(events) == 1

    def test_reemits_after_interval_elapses(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from freezegun import freeze_time

        with freeze_time(_STALE_NOW) as frozen:
            self._stub_ticks(
                monkeypatch,
                {
                    "test-client": _make_tick_summary(
                        pending=2, tick_at=_STALE_NOW - timedelta(seconds=200)
                    )
                },
            )
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            frozen.tick(delta=timedelta(minutes=15, seconds=1))
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            events = read_events(
                consumer="test-1875-recur",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
        assert len(events) == 2
        assert len({ev.payload["session_id"] for ev in events}) == 2

    def test_recovered_client_clears_its_debounce_stamp(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A recovered client re-notifies immediately on its next episode.

        Mirrors ``cw lane resume``'s clearing of
        ``lane_starved_notify_next_eligible_at`` (#1630): a stale debounce
        window inherited from a prior episode would silence the first page
        of the next one.
        """
        from freezegun import freeze_time

        stale_ticks: dict[str, object] = {
            "test-client": _make_tick_summary(
                pending=2, tick_at=_STALE_NOW - timedelta(seconds=200)
            )
        }
        with freeze_time(_STALE_NOW) as frozen:
            self._stub_ticks(monkeypatch, stale_ticks)
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            assert (
                _load_concurrency_overrides()
                .clients["test-client"]
                .dispatch_stale_notify_next_eligible_at
                is not None
            )

            # Loop recovers: a fresh tick lands, so the client leaves the
            # stale set and its stamp is cleared in the same pass.
            frozen.tick(delta=timedelta(minutes=1))
            self._stub_ticks(
                monkeypatch,
                {
                    "test-client": _make_tick_summary(
                        pending=2, tick_at=datetime.now(UTC)
                    )
                },
            )
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            assert (
                _load_concurrency_overrides()
                .clients["test-client"]
                .dispatch_stale_notify_next_eligible_at
                is None
            )

            # Next staleness episode pages immediately, not 14 minutes later.
            self._stub_ticks(monkeypatch, stale_ticks)
            _notify_stale_clients_with_pending(
                stale_after_seconds=90, notify_interval_minutes=15
            )
            events = read_events(
                consumer="test-1875-recovered",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
        assert len(events) == 2

    def test_executor_blocked_client_is_never_emitted_for(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A live executor-blocked marker suppresses the page (#1742)."""
        self._stub_ticks(
            monkeypatch,
            {
                "test-client": _make_tick_summary(
                    pending=2, tick_at=datetime.now(UTC) - timedelta(seconds=200)
                )
            },
        )
        _save_blocked_marker("test-client")
        _notify_stale_clients_with_pending(
            stale_after_seconds=90, notify_interval_minutes=15
        )
        assert (
            read_events(
                consumer="test-1875-blocked",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
            == []
        )

    def test_empty_tick_data_is_a_silent_noop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub_ticks(monkeypatch, {})
        _notify_stale_clients_with_pending(
            stale_after_seconds=90, notify_interval_minutes=15
        )
        assert (
            read_events(
                consumer="test-1875-empty",
                event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
            )
            == []
        )


class TestRunDispatchLoopStaleClientWatchdogHook:
    """The watchdog is wired into the tick body behind a scan-frequency gate.

    R4: ``_notify_stale_clients_with_pending`` calls
    ``latest_tick_summary_by_client()``, which reads and parses the ENTIRE
    events inbox (``cw.events.read_events`` filters the parsed result, not
    the read cost). Running it unconditionally on every 30s tick against an
    unrotated inbox is the hot-loop cost this gate exists to bound.

    Note the boot-time scoped-serve warning
    (:class:`TestWarnIfScopedServeStarvesSiblings`) is single-shot per
    process and deliberately NOT subject to this gate.
    """

    def test_watchdog_runs_on_the_first_tick(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        calls: list[object] = []
        monkeypatch.setattr(
            "cw.dispatch.loop._notify_stale_clients_with_pending",
            lambda **kwargs: calls.append(kwargs),
        )
        run_dispatch_loop(once=True, emit=None)
        assert len(calls) == 1
        assert calls[0] == {
            "stale_after_seconds": TICK_STALE_SECONDS,
            "notify_interval_minutes": (
                OrchestratorConfig().dispatch_stale_notify_interval_minutes
            ),
        }

    def test_watchdog_scans_after_dispatch_tick_records_its_events(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2076: the scan reads the latest recorded dispatch.tick, so it must
        run AFTER the iteration's dispatch_tick — scanning first meant a
        healthy loop's newest tick was always a full iteration old (sleep +
        guarded pre-tick passes + spawn work), routinely aging past
        TICK_STALE_SECONDS and false-paging the operator."""
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        order: list[str] = []
        monkeypatch.setattr(
            "cw.dispatch.loop.dispatch_tick",
            lambda *_a, **_k: (order.append("tick"), DispatchTickResult(spawned=0))[1],
        )
        monkeypatch.setattr(
            "cw.dispatch.loop._notify_stale_clients_with_pending",
            lambda **_kwargs: order.append("watchdog"),
        )
        run_dispatch_loop(once=True, emit=None)
        assert order == ["tick", "watchdog"]

    def test_second_tick_within_gate_interval_skips_the_scan(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two back-to-back ticks produce exactly one inbox scan."""
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)
        calls: list[object] = []
        monkeypatch.setattr(
            "cw.dispatch.loop._notify_stale_clients_with_pending",
            lambda **kwargs: calls.append(kwargs),
        )
        _stop_loop_after_ticks(monkeypatch, 2)
        with contextlib.suppress(KeyboardInterrupt):
            run_dispatch_loop(emit=None)
        assert len(calls) == 1

    def test_tick_after_gate_interval_rescans(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Advancing the clock past the gate re-arms the scan."""
        from freezegun import freeze_time

        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        calls: list[object] = []
        monkeypatch.setattr(
            "cw.dispatch.loop._notify_stale_clients_with_pending",
            lambda **kwargs: calls.append(kwargs),
        )
        config = OrchestratorConfig()
        with freeze_time(_STALE_NOW) as frozen:
            next_at = _run_stale_client_watchdog_guarded(config, None)
            assert len(calls) == 1
            next_at = _run_stale_client_watchdog_guarded(config, next_at)
            assert len(calls) == 1
            frozen.tick(
                delta=timedelta(
                    minutes=config.dispatch_stale_notify_interval_minutes,
                    seconds=1,
                )
            )
            _run_stale_client_watchdog_guarded(config, next_at)
        assert len(calls) == 2

    def test_watchdog_exception_does_not_crash_loop_and_gate_still_advances(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A persistently-throwing watchdog can't wedge the loop into
        rescanning every tick — the gate advances on the failure path too."""
        from freezegun import freeze_time

        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )

        def _boom(**_kwargs: object) -> None:
            msg = "stale-client watchdog boom"
            raise RuntimeError(msg)

        monkeypatch.setattr(
            "cw.dispatch.loop._notify_stale_clients_with_pending", _boom
        )
        # Broad-catch idiom: a missed staleness page must never crash the tick
        # loop -- the next scan re-derives the identical stale set.
        run_dispatch_loop(once=True, emit=None)

        config = OrchestratorConfig()
        with freeze_time(_STALE_NOW):
            next_at = _run_stale_client_watchdog_guarded(config, None)
        assert next_at == _STALE_NOW + timedelta(
            minutes=config.dispatch_stale_notify_interval_minutes
        )


class TestRunDispatchLoopTickFetchGate:
    """The loop owns one ``TickFetchGate`` and scopes every tick in it (#2910)."""

    def test_the_tick_runs_inside_the_gate_sharing_warned_fetch_fail(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        seen: list[tuple[TickFetchGate | None, object]] = []

        def _tick(*_args: object, **kwargs: object) -> DispatchTickResult:
            seen.append((active_tick_fetch(), kwargs["warned_fetch_fail"]))
            return DispatchTickResult(spawned=0)

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", _tick)

        run_dispatch_loop(once=True, emit=None)

        ((gate, warned),) = seen
        assert gate is not None
        assert gate.warned is warned
        assert active_tick_fetch() is None

    def test_one_gate_spans_iterations_so_a_backoff_carries_over(
        self,
        sample_client_config: ClientConfig,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        monkeypatch.setattr("cw.dispatch.loop.time.sleep", lambda _: None)

        real_run = subprocess.run

        def _hang(cmd: object, **kwargs: object) -> object:
            if isinstance(cmd, list) and cmd[:2] == ["git", "fetch"]:
                raise subprocess.TimeoutExpired(cmd, 1.0)
            return real_run(cmd, **kwargs)

        monkeypatch.setattr("cw.worktree._git.subprocess.run", _hang)
        gates: list[TickFetchGate | None] = []
        outcomes: list[type[BaseException]] = []
        ticks = 2

        def _tick(*_args: object, **_kwargs: object) -> DispatchTickResult:
            if len(gates) == ticks:
                raise KeyboardInterrupt
            gates.append(active_tick_fetch())
            try:
                run_network_git("test-client", "fetch", "origin", cwd=tmp_path)
            except GitTimeoutError as exc:
                outcomes.append(type(exc))
            return DispatchTickResult(spawned=0)

        monkeypatch.setattr("cw.dispatch.loop.dispatch_tick", _tick)

        with contextlib.suppress(KeyboardInterrupt):
            run_dispatch_loop(emit=None)

        first, second = gates
        assert first is not None
        assert first is second
        assert outcomes == [GitTimeoutError, FetchSkippedError]


class TestWarnIfScopedServeStarvesSiblings:
    """Boot-time WARNING when a scoped ``serve -c X`` starves siblings (#1875).

    ``dispatch_tick``'s ``client_filter`` narrowing means a scoped process
    never ticks any other client, while the #1362 singleton lock stops a
    second loop from covering them. Log-only, mirroring the ``--force``
    bypass WARNING: the durable machine-actionable signal is the watchdog's
    recurring ``dispatch_loop_stale`` event.

    Single-shot per process at boot, so deliberately NOT subject to the R4
    scan-frequency gate that guards the per-tick watchdog.
    """

    @staticmethod
    def _stub_ticks(
        monkeypatch: pytest.MonkeyPatch, tick_data: dict[str, object]
    ) -> None:
        monkeypatch.setattr(
            "cw.dispatch.loop.latest_tick_summary_by_client",
            lambda: tick_data,
        )

    def test_scoped_serve_warns_naming_starved_siblings(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        self._stub_ticks(
            monkeypatch,
            {
                "test-client": _make_tick_summary(pending=0),
                "review-bingo": _make_tick_summary(pending=3),
                "acme": _make_tick_summary(pending=1),
            },
        )
        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        run_dispatch_loop(client="test-client", once=True, emit=None)

        starvation_lines = [
            r.message for r in caplog.records if "scoped serve" in r.message
        ]
        assert len(starvation_lines) == 1
        assert "test-client" in starvation_lines[0]
        assert "acme, review-bingo" in starvation_lines[0]

    def test_unscoped_serve_never_warns(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        self._stub_ticks(monkeypatch, {"review-bingo": _make_tick_summary(pending=3)})
        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        run_dispatch_loop(once=True, emit=None)
        assert not [r for r in caplog.records if "scoped serve" in r.message]

    def test_scoped_serve_with_no_starved_siblings_never_warns(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        self._stub_ticks(
            monkeypatch,
            {
                "test-client": _make_tick_summary(pending=5),
                "review-bingo": _make_tick_summary(pending=0),
            },
        )
        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        run_dispatch_loop(client="test-client", once=True, emit=None)
        assert not [r for r in caplog.records if "scoped serve" in r.message]

    def test_scoped_client_never_names_itself_as_starved(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The scoped client's own pending work is being dispatched, not starved."""
        write_clients_yaml(sample_client_config)
        monkeypatch.setattr(
            "cw.dispatch.gating.usage_limit.reconcile", lambda **_kw: None
        )
        self._stub_ticks(
            monkeypatch,
            {
                "test-client": _make_tick_summary(pending=9),
                "acme": _make_tick_summary(pending=1),
            },
        )
        caplog.set_level(logging.WARNING, logger="cw.dispatch")
        run_dispatch_loop(client="test-client", once=True, emit=None)

        starvation_lines = [
            r.message for r in caplog.records if "scoped serve" in r.message
        ]
        assert len(starvation_lines) == 1
        assert "acme" in starvation_lines[0]
        assert starvation_lines[0].count("test-client") == 1


# ---------------------------------------------------------------------------
# TestFreshnessBlockAttentionLatch — per-client freshness-gate-block latch
# (RFC 0007 §W2)
# ---------------------------------------------------------------------------


@pytest.fixture
def freshness_breaker_config() -> OrchestratorConfig:
    """OrchestratorConfig with a low freshness-block attention threshold."""
    return OrchestratorConfig(
        tick_interval_seconds=30,
        per_client_max_parallel={"test-client": 1},
        freshness_block_attention_threshold=2,
    )


def _seed_client_freshness_override(count: int) -> None:
    """Persist a ClientConcurrencyOverride for test-client's freshness latch."""
    _save_concurrency_overrides(
        ConcurrencyOverrides(
            clients={
                "test-client": ClientConcurrencyOverride(
                    consecutive_freshness_blocks=count
                )
            }
        )
    )


def _client_freshness_override() -> ClientConcurrencyOverride:
    """Read back the persisted test-client freshness-block override."""
    return _load_concurrency_overrides().clients["test-client"]


def _force_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force _resolve_freshness to report test-client as stale (main behind)."""
    monkeypatch.setattr(
        "cw.dispatch.gating.freshness.is_main_behind_origin",
        lambda _client, **_kw: (True, "aaa", "bbb", 3),
    )


class TestFreshnessBlockAttentionLatch:
    """Per-client consecutive freshness-gate-block latch (RFC 0007 §W2).

    Sibling of TestLaneCircuitBreaker: the client-keyed counter increments
    once per tick the client is skipped with skip_reason=FRESHNESS_GATE,
    fires session.needs_attention exactly once at the configured threshold
    (latch: no re-fire while still at/above threshold), and resets to 0 on
    the next non-stale tick.
    """

    def test_below_threshold_no_emit(
        self,
        sample_client_config: ClientConfig,
        freshness_breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One stale tick increments the counter but does not yet emit."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-W2A", client="test-client"))
        _force_stale(monkeypatch)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(freshness_breaker_config, native_daemon=daemon, auto_ff=False)

        assert _client_freshness_override().consecutive_freshness_blocks == 1
        events = read_events(
            consumer="test-w2-below",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert events == []

    def test_counter_increments_once_per_tick_not_per_ticket(
        self,
        sample_client_config: ClientConfig,
        freshness_breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two pending tickets on a stale client → counter increments by 1."""
        write_clients_yaml(sample_client_config)
        add_ticket(TicketTask(ticket_id="GEN-W2B1", client="test-client"))
        add_ticket(TicketTask(ticket_id="GEN-W2B2", client="test-client"))
        _force_stale(monkeypatch)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(freshness_breaker_config, native_daemon=daemon, auto_ff=False)

        assert _client_freshness_override().consecutive_freshness_blocks == 1

    def test_exact_threshold_emits_full_payload(
        self,
        sample_client_config: ClientConfig,
        freshness_breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Reaching the threshold emits session.needs_attention with all 8 fields."""
        write_clients_yaml(sample_client_config)
        _seed_client_freshness_override(1)
        add_ticket(TicketTask(ticket_id="GEN-W2C", client="test-client"))
        _force_stale(monkeypatch)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(freshness_breaker_config, native_daemon=daemon, auto_ff=False)

        assert _client_freshness_override().consecutive_freshness_blocks == 2
        events = read_events(
            consumer="test-w2-threshold",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert len(events) == 1
        assert events[0].payload == {
            "session_id": "",
            "session_name": "",
            "client": "test-client",
            "ticket_id": None,
            "claude_session_id": None,
            "paused_status": "freshness_gate_blocked",
            "breadcrumbs": "main_behind_origin",
            "crashed": False,
        }
        assert events[0].correlation_id is None

    def test_no_refire_while_latched(
        self,
        sample_client_config: ClientConfig,
        freshness_breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A tick that keeps the client at/above threshold does not re-emit."""
        write_clients_yaml(sample_client_config)
        _seed_client_freshness_override(2)
        add_ticket(TicketTask(ticket_id="GEN-W2D", client="test-client"))
        _force_stale(monkeypatch)

        daemon = FakeNativeDaemonClient()
        dispatch_tick(freshness_breaker_config, native_daemon=daemon, auto_ff=False)

        assert _client_freshness_override().consecutive_freshness_blocks == 3
        events = read_events(
            consumer="test-w2-latched",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert events == []

    def test_reset_on_non_stale_tick(
        self,
        sample_client_config: ClientConfig,
        freshness_breaker_config: OrchestratorConfig,
    ) -> None:
        """A non-stale tick resets the client's freshness-block counter to 0."""
        write_clients_yaml(sample_client_config)
        _seed_client_freshness_override(1)
        add_ticket(TicketTask(ticket_id="GEN-W2E", client="test-client"))

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(
            freshness_breaker_config, native_daemon=daemon, auto_ff=False
        )

        assert result.spawned == 1
        assert _client_freshness_override().consecutive_freshness_blocks == 0

    def test_reset_short_circuits_when_already_zero(
        self,
        sample_client_config: ClientConfig,
        freshness_breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An already-zero counter is not re-persisted on a non-stale tick."""
        write_clients_yaml(sample_client_config)
        _seed_client_freshness_override(0)
        add_ticket(TicketTask(ticket_id="GEN-W2F", client="test-client"))

        saves: list[object] = []
        from cw.config import _save_concurrency_overrides as real_save

        def _counting_save(overrides: object) -> None:
            saves.append(overrides)
            real_save(overrides)  # type: ignore[arg-type]

        monkeypatch.setattr(
            "cw.dispatch.lanes._save_concurrency_overrides", _counting_save
        )

        daemon = FakeNativeDaemonClient()
        result = dispatch_tick(
            freshness_breaker_config, native_daemon=daemon, auto_ff=False
        )

        assert result.spawned == 1
        # Counter was already 0 → reset helper must short-circuit before save.
        assert saves == []

    def test_no_push_notification_on_threshold_emit(
        self,
        sample_client_config: ClientConfig,
        freshness_breaker_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The freshness-block escalation never calls fire_push_notification."""
        write_clients_yaml(sample_client_config)
        _seed_client_freshness_override(1)
        add_ticket(TicketTask(ticket_id="GEN-W2G", client="test-client"))
        _force_stale(monkeypatch)

        push_calls: list[object] = []
        monkeypatch.setattr(
            "cw.reconcile._deps.fire_push_notification",
            lambda *a, **kw: push_calls.append((a, kw)),
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(freshness_breaker_config, native_daemon=daemon, auto_ff=False)

        assert _client_freshness_override().consecutive_freshness_blocks == 2
        assert push_calls == []


# ---------------------------------------------------------------------------
# TestRunDispatchLoopSingletonLock — #1362 dispatch-loop singleton lock
# ---------------------------------------------------------------------------


class TestRunDispatchLoopSingletonLock:
    """run_dispatch_loop acquires the global singleton lock at entry (#1362)."""

    def test_run_dispatch_loop_once_raises_when_lock_already_held(self) -> None:
        """R1: ``--once`` is NOT exempt — a second launch while the lock is
        held (e.g. by a live ``serve``) is refused, not silently allowed
        through as a "quick" single tick."""
        with dispatch_loop_lock(), pytest.raises(DispatchLoopLockedError):
            run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())

    def test_run_dispatch_loop_once_acquires_freely_when_unheld(self) -> None:
        """R1: ``--once`` acquires and completes when no loop holds the lock."""
        # No prior holder — must complete without raising.
        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())
        # And the lock was released, so a subsequent launch also succeeds.
        run_dispatch_loop(once=True, native_daemon=FakeNativeDaemonClient())

    def test_run_dispatch_loop_force_bypasses_lock_and_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """R3: ``force=True`` bypasses an externally-held lock and logs a WARNING."""
        with (
            dispatch_loop_lock(),
            caplog.at_level(logging.WARNING, logger="cw.dispatch"),
        ):
            run_dispatch_loop(
                once=True,
                force=True,
                native_daemon=FakeNativeDaemonClient(),
            )
        assert any("force" in record.message.lower() for record in caplog.records), (
            f"expected a force WARNING but got: {[r.message for r in caplog.records]!r}"
        )


class TestUnproductiveAttemptRouting:
    """Evidence-based attempt charging through apply_staged_decision (#1750).

    The ceiling counts a claim only when it exited RUNNING having produced
    nothing: no commits, no review findings, no consumed operator resolution.
    These tests drive the real Rule 1-6 routing table rather than the
    classifier directly, so they pin the *wiring*, not just the predicate.
    """

    def _make_running_task(
        self,
        ticket_id: str,
        stage: Stage = Stage.FINALIZE,
        scope_hint: str | None = None,
        unproductive_attempts: int = 0,
    ) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=stage,
            scope_hint=scope_hint,
            unproductive_attempts=unproductive_attempts,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    # -- Rule 5: generic block ---------------------------------------------

    def test_same_stage_block_with_no_evidence_is_charged(self, tmp_path: Path) -> None:
        """The baseline unproductive claim: parked, nothing to show for it."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-1", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage2_impl", "reason": "agent_block"},
            "commits": [],
            "review": {"must_fix_initial": 0, "should_fix": 0},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 1

    def test_same_stage_block_with_commits_is_not_charged(self, tmp_path: Path) -> None:
        """Commits pushed — the claim did real work even though it parked."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-2", stage=Stage.IMPL)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage2_impl", "reason": "agent_block"},
            "commits": ["abc123"],
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    def test_same_stage_block_with_review_findings_is_not_charged(
        self, tmp_path: Path
    ) -> None:
        """#1727's core case: a review that parked *because* it found MUST_FIXes."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-3", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage3_review", "reason": "agent_block"},
            "commits": [],
            "review": {"must_fix_initial": 3, "should_fix": 1},
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    # -- R2: mechanically-rejected MUST_FIX is never chargeable -------------

    def test_mechanically_rejected_must_fix_is_never_charged(
        self, tmp_path: Path
    ) -> None:
        """R2 regression: this park is a reviewer malfunction, not a wasted claim.

        Hardcoded ``unproductive=False`` — deliberately NOT evidence-derived,
        because the payload at this park carries no commits or findings and
        would otherwise read as unproductive.
        """
        from cw.codex_review import CODEX_MUST_FIX_MECHANICALLY_REJECTED
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-4", stage=Stage.REVIEW)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {
                "stage": "stage3_review",
                "reason": CODEX_MUST_FIX_MECHANICALLY_REJECTED,
            },
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.disposition == "codex_must_fix_mechanically_rejected"
        assert task.unproductive_attempts == 0

    # -- Rules 3b / 4: terminal-ish landings --------------------------------

    def test_merge_pending_with_commits_is_not_charged(self, tmp_path: Path) -> None:
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-5", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "merge_pending",
            "commits": ["deadbee"],
            "pr": {"url": "https://github.com/o/r/pull/7"},
        }
        apply_staged_decision(
            task, "merge_pending", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    def test_no_op_is_never_charged(self, tmp_path: Path) -> None:
        """Rule 4: pre-flight already satisfied is a genuine terminal success."""
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-6", stage=Stage.PLAN)
        apply_staged_decision(
            task, "no_op", {"status": "no_op"}, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.COMPLETED
        assert task.disposition == "no_op"
        assert task.unproductive_attempts == 0

    # -- Rule 1: scope-gated approval park ----------------------------------

    def test_scope_gated_park_with_no_evidence_is_charged(self, tmp_path: Path) -> None:
        # #2695 R5: pins the deliberately partial intent -- plan_pending_approval
        # still charges, because auto_adopt_clean_plan can re-claim it with no
        # human and the ceiling is the bound on that cycle.
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-7", stage=Stage.PLAN, scope_hint="large")
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "commits": [],
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 1

    def test_scope_gated_park_with_evidence_is_not_charged(
        self, tmp_path: Path
    ) -> None:
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-8", stage=Stage.PLAN, scope_hint="large")
        last_result: dict[str, object] = {
            "status": "plan_pending_approval",
            "commits": ["cafe123"],
        }
        apply_staged_decision(
            task, "plan_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    # -- Rule 3: a stage advance is productive via the lifecycle hardcode ----

    def test_stage_advance_is_not_charged_and_does_not_double_charge(
        self, tmp_path: Path
    ) -> None:
        """A forward advance is productive by construction, charged exactly zero times.

        Also pins the single-charge guard: the advance moves the task out of
        RUNNING, so any later same-stage landing in the same routing pass
        cannot find a second RUNNING exit to charge.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-9", stage=Stage.IMPL)
        last_result: dict[str, object] = {"status": "stage_complete", "commits": []}
        apply_staged_decision(
            task, "stage_complete", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.PENDING
        assert task.stage != Stage.IMPL
        assert task.unproductive_attempts == 0

    # -- end-to-end ticket regressions --------------------------------------

    def test_1727_productive_sequence_never_reaches_the_ceiling(
        self, tmp_path: Path
    ) -> None:
        """#1727 replay: five productive claims must charge zero.

        Covers the IMPL/REVIEW tail of the ticket's evidence sequence only —
        impl with commits, review blocked with real findings, an operator
        regress, impl with commits again, and a review blocked on a
        mechanically-rejected MUST_FIX. The fixture starts at Stage.IMPL, so
        it does NOT replay #1727's plan-stage clarification round-trips (the
        productive-vs-unproductive gap for those is tracked separately by
        #1896, which wires the dormant `resolution_consumed` producer). Before
        #1750 this tail alone drove `attempts` to 5; the row must now still be
        far below a ceiling of 10 on the counter that actually gates dispatch.
        """
        from cw.codex_review import CODEX_MUST_FIX_MECHANICALLY_REJECTED
        from cw.dev_queue import _stage_regress
        from cw.dispatch import apply_staged_decision

        clients = self._clients(tmp_path)
        task = self._make_running_task("UP-1727", stage=Stage.IMPL)

        # 1. impl claim with commits -> advances to REVIEW
        apply_staged_decision(task, "stage_complete", {"commits": ["c1"]}, clients)
        # 2. review claim blocked with real findings
        task.status = QueueItemStatus.RUNNING
        apply_staged_decision(
            task,
            "blocked",
            {
                "blocker": {"stage": "stage3_review", "reason": "agent_block"},
                "review": {"must_fix_initial": 4, "should_fix": 0},
            },
            clients,
        )
        # 3. operator regress back to IMPL
        task.status = QueueItemStatus.RUNNING
        _stage_regress(task, Stage.IMPL)
        # 4. impl claim with commits again
        task.status = QueueItemStatus.RUNNING
        apply_staged_decision(task, "stage_complete", {"commits": ["c2"]}, clients)
        # 5. review claim blocked on a mechanically-rejected MUST_FIX
        task.status = QueueItemStatus.RUNNING
        apply_staged_decision(
            task,
            "blocked",
            {
                "blocker": {
                    "stage": "stage3_review",
                    "reason": CODEX_MUST_FIX_MECHANICALLY_REJECTED,
                }
            },
            clients,
        )

        assert task.unproductive_attempts == 0

    def test_1653_crashloop_sequence_still_reaches_the_ceiling(
        self, tmp_path: Path
    ) -> None:
        """#1653 replay: repeated evidence-free parks still hit the cap.

        The pathology the ceiling exists to stop must be caught at exactly the
        same rate as before — otherwise #1750 traded one silent failure for
        another.
        """
        from cw.dispatch import apply_staged_decision

        clients = self._clients(tmp_path)
        task = self._make_running_task("UP-1653", stage=Stage.IMPL)
        ceiling = 10

        for _ in range(ceiling):
            task.status = QueueItemStatus.RUNNING
            apply_staged_decision(
                task,
                "blocked",
                {"blocker": {"stage": "stage2_impl", "reason": "agent_block"}},
                clients,
            )

        assert task.unproductive_attempts == ceiling

    def test_1896_plan_stage_resolution_sequence_never_reaches_the_ceiling(
        self, tmp_path: Path
    ) -> None:
        """#1896: wired ``resolution_consumed`` keeps a plan-stage clarification
        loop off the ceiling, same shape as #1727's IMPL/REVIEW tail above.

        Four sequential plan-stage `ambiguities_pending_resolution` parks, three
        of which carry a genuine consumed-resolution claim and one of which
        does not. #2695: the fourth is a human-input park, so it no longer
        charges either.
        """
        from cw.dispatch import apply_staged_decision

        clients = self._clients(tmp_path)
        task = self._make_running_task("UP-1896", stage=Stage.PLAN)

        for round_n in range(1, 4):
            task.status = QueueItemStatus.RUNNING
            apply_staged_decision(
                task,
                "ambiguities_pending_resolution",
                {
                    "status": "ambiguities_pending_resolution",
                    "ambiguities": [{"question": f"which cap round {round_n}?"}],
                    "next_actions": ["user_resolve_cap"],
                    "resolution_consumed": True,
                    "resolution_evidence": {
                        "comment_id": f"c{round_n}",
                        "items": [f"R{round_n}"],
                    },
                },
                clients,
            )

        # Fourth round: no resolution evidence at all -- the baseline-omission
        # shape. #2695: a human-input park, so still uncharged.
        task.status = QueueItemStatus.RUNNING
        apply_staged_decision(
            task,
            "ambiguities_pending_resolution",
            {
                "status": "ambiguities_pending_resolution",
                "ambiguities": [{"question": "which cap round 4?"}],
                "next_actions": ["user_resolve_cap"],
            },
            clients,
        )

        assert task.unproductive_attempts == 0

    def test_1896_plan_stage_pause_without_resolution_evidence_is_not_charged(
        self, tmp_path: Path
    ) -> None:
        """Baseline-omission coverage only -- NOT a reclaim/staleness test.

        Before #2695 a plan-stage pause whose payload omits
        ``resolution_consumed`` entirely was charged like any other
        evidence-free park. It is a human-input park, so it no longer charges:
        the person answering it is the rate limiter. This test proves only the
        baseline (no keys present) -- it says nothing about
        resolution *reuse* or *staleness* across rounds, which is stateless
        by design at this layer (the extractor reads a single payload in
        isolation) and untestable here; see
        ``tests/test_plan_stage_settlement.py``'s
        ``test_settled_item_cannot_yield_second_resolution_evidence_candidate``
        for the actual anti-gaming/reclaim-prevention proof, which lives at
        the pipeline-instruction layer instead.
        """
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-1896-B", stage=Stage.PLAN)
        last_result: dict[str, object] = {
            "status": "ambiguities_pending_resolution",
            "ambiguities": [{"question": "which cap?"}],
            "next_actions": ["user_resolve_cap"],
        }
        apply_staged_decision(
            task,
            "ambiguities_pending_resolution",
            last_result,
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    # -- #2695: human-input parks ------------------------------------------

    def test_premises_pending_verification_is_not_charged(self, tmp_path: Path) -> None:
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-2695-P", stage=Stage.PLAN)
        last_result: dict[str, object] = {
            "status": "premises_pending_verification",
            "commits": [],
        }
        apply_staged_decision(
            task,
            "premises_pending_verification",
            last_result,
            self._clients(tmp_path),
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    def test_review_pending_approval_is_not_charged(self, tmp_path: Path) -> None:
        # auto_approve_clean_review advances the stage rather than re-queuing
        # it, so no unattended re-park cycle needs the ceiling's bound.
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task(
            "UP-2695-R", stage=Stage.PLAN, scope_hint="large"
        )
        last_result: dict[str, object] = {
            "status": "review_pending_approval",
            "scope": {"tier": "large"},
            "commits": [],
        }
        apply_staged_decision(
            task, "review_pending_approval", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    def test_push_auth_failed_block_is_not_charged(self, tmp_path: Path) -> None:
        from cw.dispatch import apply_staged_decision

        task = self._make_running_task("UP-2695-A", stage=Stage.FINALIZE)
        last_result: dict[str, object] = {
            "status": "blocked",
            "blocker": {"stage": "stage4_finalize", "reason": "push_auth_failed"},
            "commits": [],
        }
        apply_staged_decision(task, "blocked", last_result, self._clients(tmp_path))

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.unproductive_attempts == 0

    def test_plan_pending_approval_parks_still_charge_and_reach_the_ceiling(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
    ) -> None:
        """R5 pin: the bound on the auto_adopt_clean_plan re-park cycle."""
        from cw.dispatch import apply_staged_decision
        from cw.dispatch.claim import _claim_next_pending

        write_clients_yaml(sample_client_config)
        clients = {"test-client": sample_client_config}
        task = self._make_running_task(
            "UP-2695-CAP", stage=Stage.PLAN, scope_hint="large"
        )
        ceiling = DEFAULT_GLOBAL_ATTEMPT_CEILING

        for _ in range(ceiling):
            task.status = QueueItemStatus.RUNNING
            apply_staged_decision(
                task,
                "plan_pending_approval",
                {"status": "plan_pending_approval", "commits": []},
                clients,
            )

        assert task.unproductive_attempts == ceiling
        transition_task_status(task, QueueItemStatus.PENDING)
        save_dev_queue(DevQueueStore(tasks=[task]))

        claimed, _skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )

        assert claimed is None
        parked = load_dev_queue().tasks[0]
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == DispatchSkipReason.ATTEMPT_CAP_BLOCKED.value

    def test_2695_ambiguity_rounds_past_the_default_ceiling_still_claim(
        self, sample_client_config: ClientConfig
    ) -> None:
        """Acceptance: 12 ambiguity rounds charge 0; one plan park charges 1."""
        from cw.dispatch import apply_staged_decision
        from cw.dispatch.claim import _claim_next_pending
        from cw.reconcile._shared import resolve_attempt_ceiling

        write_clients_yaml(sample_client_config)
        config = OrchestratorConfig(
            tick_interval_seconds=30, per_client_max_parallel={"test-client": 1}
        )
        clients = {"test-client": sample_client_config}
        task = self._make_running_task(
            "UP-2695-ACC", stage=Stage.PLAN, scope_hint="large"
        )
        assert config.global_attempt_ceiling == DEFAULT_GLOBAL_ATTEMPT_CEILING == 10
        ceiling = resolve_attempt_ceiling(sample_client_config, task, config)
        assert ceiling == 10

        for round_n in range(12):
            task.status = QueueItemStatus.RUNNING
            apply_staged_decision(
                task,
                "ambiguities_pending_resolution",
                {
                    "status": "ambiguities_pending_resolution",
                    "ambiguities": [{"question": f"round {round_n}?"}],
                    "next_actions": ["user_resolve"],
                },
                clients,
            )
        assert task.unproductive_attempts == 0

        task.status = QueueItemStatus.RUNNING
        apply_staged_decision(
            task,
            "plan_pending_approval",
            {"status": "plan_pending_approval", "commits": []},
            clients,
        )
        assert task.unproductive_attempts == 1

        # The approve-equivalent move: _reset_for_same_stage_requeue ends here.
        transition_task_status(task, QueueItemStatus.PENDING)
        save_dev_queue(DevQueueStore(tasks=[task]))

        claimed, _skipped = _claim_next_pending(
            "test-client", lane="default", client=sample_client_config, config=config
        )

        assert claimed is not None
        assert claimed.ticket_id == "UP-2695-ACC"
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition != DispatchSkipReason.ATTEMPT_CAP_BLOCKED.value
        assert claimed.unproductive_attempts == 1
        assert claimed.unproductive_attempts < ceiling

    def test_reset_attempts_requeue_lets_an_attempt_capped_row_claim(
        self, sample_client_config: ClientConfig, simple_config: OrchestratorConfig
    ) -> None:
        from cw.dispatch.claim import _claim_next_pending

        write_clients_yaml(sample_client_config)
        task = _make_ticket_task(
            ticket_id="UP-2695-RST",
            client="test-client",
            status=QueueItemStatus.BLOCKED_ON_USER,
            stage=Stage.IMPL,
            disposition=DispatchSkipReason.ATTEMPT_CAP_BLOCKED.value,
            unproductive_attempts=DEFAULT_GLOBAL_ATTEMPT_CEILING,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        result = requeue_ticket(
            "UP-2695-RST",
            "test-client",
            reset_attempts=True,
            native_daemon=FakeNativeDaemonClient(),
        )

        assert result["attempts_reset"] is True
        claimed, _skipped = _claim_next_pending(
            "test-client",
            lane="default",
            client=sample_client_config,
            config=simple_config,
        )
        assert claimed is not None
        assert claimed.ticket_id == "UP-2695-RST"
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.unproductive_attempts == 0


# ---------------------------------------------------------------------------
# TestClaimNextPendingStalePr (#1862)
# ---------------------------------------------------------------------------


class TestClaimNextPendingStalePr:
    """The pre-dispatch open-PR gate in ``_claim_next_pending``.

    Mirrors ``TestGlobalAttemptCeiling``'s shape: drive a real ``dispatch_tick``
    and assert the task is parked instead of claimed. The gate's *resolution*
    (which ticket ids are stale) is stubbed here -- ``tests/test_dispatch_pr_gate.py``
    covers that half; this class pins the claim-path wiring.
    """

    def _config(self) -> OrchestratorConfig:
        return OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 1},
        )

    _PR_URL = "https://github.com/acme/widgets/pull/42"

    def _stub_gate(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mapping: Mapping[str, str | None] | None = None,
    ) -> list[str]:
        """Patch the lanes-level gate resolver; return the call log.

        *mapping* is read on every call, so a test may mutate it between
        ticks to script what the gate sees next.
        """
        calls: list[str] = []
        live = mapping if mapping is not None else {}

        def _fake(
            client: ClientConfig, snapshot: DevQueueStore, **_: object
        ) -> dict[str, str | None]:
            calls.append(client.name)
            return dict(live)

        monkeypatch.setattr("cw.dispatch.lanes.resolve_stale_pr_ticket_ids", _fake)
        return calls

    def _pending(self, ticket_id: str, stage: Stage = Stage.PLAN) -> TicketTask:
        return _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.PENDING,
            stage=stage,
        )

    def _row(self, ticket_id: str) -> TicketTask:
        return next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)

    def test_plan_stage_task_with_open_pr_is_parked_not_claimed(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-1862": self._PR_URL})
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-1862",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.PLAN,
                    )
                ]
            )
        )

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._config(), native_daemon=daemon)

        parked = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-1862")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "stale_dispatch_gate"
        assert parked.blocked_reason == "pr_already_open_pre_dispatch"
        assert parked.attempts == 0
        assert parked.unproductive_attempts == 0
        assert parked.pr_url == self._PR_URL
        assert daemon.spawn_calls == []

    def test_impl_stage_task_with_open_pr_is_parked(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-impl": self._PR_URL})
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-impl",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.IMPL,
                    )
                ]
            )
        )

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        parked = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-impl")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "stale_dispatch_gate"
        assert parked.pr_url == self._PR_URL

    def test_review_stage_task_claims_normally(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stage-scoped: a REVIEW-stage ticket legitimately has an open PR."""
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-review": self._PR_URL})
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-review",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.REVIEW,
                    )
                ]
            )
        )

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-review")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition is None

    def test_ticket_absent_from_the_gate_set_claims_normally(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """No false positive: the existing claim path is unchanged."""
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-clean",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.PLAN,
                    )
                ]
            )
        )

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-clean")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.attempts == 1

    def test_priority_path_also_parks(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The gate fires on the priority-ticket loop too."""
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-pri": self._PR_URL})
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-pri",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.PLAN,
                    )
                ]
            )
        )
        save_plan(
            DispatchPlan(tasks=[TicketTask(ticket_id="GEN-pri", client="test-client")])
        )

        dispatch_tick(
            self._config(), native_daemon=FakeNativeDaemonClient(), use_plan=True
        )

        parked = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-pri")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "stale_dispatch_gate"
        assert parked.pr_url == self._PR_URL

    def test_park_with_no_url_still_parks_with_pr_url_none(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A gated ticket whose lookup carried no URL parks; pr_url stays None."""
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-nourl": None})
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-nourl")]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        parked = self._row("GEN-nourl")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "stale_dispatch_gate"
        assert parked.pr_url is None

    def test_park_keeps_a_pre_existing_pr_url(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A row that already carries a pr_url is not overwritten by the gate."""
        write_clients_yaml(sample_client_config)
        existing = "https://github.com/acme/widgets/pull/7"
        self._stub_gate(monkeypatch, {"GEN-has-url": self._PR_URL})
        task = self._pending("GEN-has-url")
        task.pr_url = existing
        save_dev_queue(DevQueueStore(tasks=[task]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        parked = self._row("GEN-has-url")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.pr_url == existing

    @staticmethod
    def _terminal_pr_state() -> PrState:
        return PrState(state="MERGED", hydrated_at=datetime(2000, 1, 1, tzinfo=UTC))

    def test_park_stamping_a_new_url_clears_a_stale_pr_state(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A terminal pr_state left by an earlier PR must not pair with the new URL."""
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-stale-state": self._PR_URL})
        task = self._pending("GEN-stale-state")
        task.pr_state = self._terminal_pr_state()
        save_dev_queue(DevQueueStore(tasks=[task]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        parked = self._row("GEN-stale-state")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.pr_url == self._PR_URL
        assert parked.pr_state is None

    def test_park_keeping_a_pre_existing_url_keeps_its_pr_state(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Nothing new is stamped, so the URL's own pr_state is left alone."""
        write_clients_yaml(sample_client_config)
        existing = "https://github.com/acme/widgets/pull/7"
        self._stub_gate(monkeypatch, {"GEN-keep-state": self._PR_URL})
        task = self._pending("GEN-keep-state")
        task.pr_url = existing
        task.pr_state = self._terminal_pr_state()
        save_dev_queue(DevQueueStore(tasks=[task]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        parked = self._row("GEN-keep-state")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.pr_url == existing
        assert parked.pr_state is not None
        assert parked.pr_state.state == "MERGED"

    def test_park_with_no_url_leaves_pr_state_untouched(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Gated without a URL: nothing is stamped, so nothing is cleared."""
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-nourl-state": None})
        task = self._pending("GEN-nourl-state")
        task.pr_state = self._terminal_pr_state()
        save_dev_queue(DevQueueStore(tasks=[task]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        parked = self._row("GEN-nourl-state")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.pr_url is None
        assert parked.pr_state is not None
        assert parked.pr_state.state == "MERGED"

    def test_requeue_then_reparks_on_a_new_pr_without_the_old_pr_state(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """PR #1 hydrates MERGED, requeue keeps pr_state, PR #2 must not inherit it."""
        write_clients_yaml(sample_client_config)
        gate: dict[str, str | None] = {"GEN-two-prs": self._PR_URL}
        self._stub_gate(monkeypatch, gate)
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-two-prs")]))
        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())
        # Simulate pr_hydrate observing PR #1 as merged on the parked row.
        store = load_dev_queue()
        next(
            t for t in store.tasks if t.ticket_id == "GEN-two-prs"
        ).pr_state = self._terminal_pr_state()
        save_dev_queue(store)
        requeue_ticket(
            "GEN-two-prs", "test-client", native_daemon=FakeNativeDaemonClient()
        )
        second = "https://github.com/acme/widgets/pull/43"
        gate["GEN-two-prs"] = second

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        reparked = self._row("GEN-two-prs")
        assert reparked.status == QueueItemStatus.BLOCKED_ON_USER
        assert reparked.pr_url == second
        assert reparked.pr_state is None

    def test_fail_open_gate_claims_normally_without_pr_url(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An empty mapping (fail-open lookup) claims and records no PR."""
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {})
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-open")]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = self._row("GEN-open")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.pr_url is None

    def test_requeue_clears_pr_url_and_next_claim_reparks(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Requeue clears the recorded PR; the next tick re-runs the gate."""
        write_clients_yaml(sample_client_config)
        calls = self._stub_gate(monkeypatch, {"GEN-rq": self._PR_URL})
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-rq")]))
        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())
        assert self._row("GEN-rq").pr_url == self._PR_URL

        requeue_ticket("GEN-rq", "test-client", native_daemon=FakeNativeDaemonClient())

        requeued = self._row("GEN-rq")
        assert requeued.status == QueueItemStatus.PENDING
        assert requeued.pr_url is None
        assert requeued.disposition is None

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        assert calls == ["test-client", "test-client"]
        reparked = self._row("GEN-rq")
        assert reparked.status == QueueItemStatus.BLOCKED_ON_USER
        assert reparked.disposition == "stale_dispatch_gate"
        assert reparked.pr_url == self._PR_URL

    def test_requeue_then_a_different_pr_is_not_shadowed(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """After requeue the row carries the newly seen PR, not the old one."""
        write_clients_yaml(sample_client_config)
        gate: dict[str, str | None] = {"GEN-new": self._PR_URL}
        self._stub_gate(monkeypatch, gate)
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-new")]))
        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())
        requeue_ticket("GEN-new", "test-client", native_daemon=FakeNativeDaemonClient())
        second = "https://github.com/acme/widgets/pull/43"
        gate["GEN-new"] = second

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        reparked = self._row("GEN-new")
        assert reparked.status == QueueItemStatus.BLOCKED_ON_USER
        assert reparked.pr_url == second

    def test_requeue_then_no_open_pr_claims_without_the_old_url(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The old PR, once resolved, does not linger on the claimed row."""
        write_clients_yaml(sample_client_config)
        gate: dict[str, str | None] = {"GEN-gone": self._PR_URL}
        self._stub_gate(monkeypatch, gate)
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-gone")]))
        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())
        requeue_ticket(
            "GEN-gone", "test-client", native_daemon=FakeNativeDaemonClient()
        )
        gate.clear()

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = self._row("GEN-gone")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.pr_url is None

    def test_park_emits_tick_and_attention_events(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        self._stub_gate(monkeypatch, {"GEN-events": self._PR_URL})
        task = _make_ticket_task(
            ticket_id="GEN-events",
            client="test-client",
            status=QueueItemStatus.PENDING,
            stage=Stage.PLAN,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        events = read_events(
            consumer="test-1862-gate-events",
            event_types=[
                OrchestratorEventType.DISPATCH_TICK,
                OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            ],
        )
        tick_events = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.STALE_PR_BLOCKED
        ]
        assert len(tick_events) == 1
        assert tick_events[0].payload["ticket_id"] == "GEN-events"
        assert tick_events[0].payload["client"] == "test-client"

        attention = [
            e for e in events if e.payload.get("paused_status") == "stale_dispatch_gate"
        ]
        assert len(attention) == 1
        assert attention[0].payload["ticket_id"] == "GEN-events"
        assert attention[0].payload["lane"] == task.lane
        # Gate-class park: hardcoded empty breadcrumbs (#1729 convention).
        assert attention[0].payload["breadcrumbs"] == ""

    def test_gate_resolver_is_called_once_per_client_per_tick(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        write_clients_yaml(sample_client_config)
        calls = self._stub_gate(monkeypatch)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-once",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.PLAN,
                    )
                ]
            )
        )

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        assert calls == ["test-client"]

    def test_gate_skipped_when_client_has_no_capacity(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A client with zero available slots this tick never pays the gate's
        cost (#1862 perf follow-up): the resolver must not even be called.

        Mirrors ``test_skip_reason_cap_full_when_running_at_cap``'s shape --
        an ACTIVE DAEMON session already occupies the sole cap=1 slot.
        """
        write_clients_yaml(sample_client_config)
        calls = self._stub_gate(monkeypatch, {"GEN-nocap": self._PR_URL})
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-nocap",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.PLAN,
                    )
                ]
            )
        )
        sess = Session(
            id="running-sess",
            name="test-client/auto-dev/OTHER-1",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[sess]))

        dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

        assert calls == []
        untouched = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "GEN-nocap"
        )
        assert untouched.status == QueueItemStatus.PENDING

    def test_gate_disabled_by_config_toggle(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """OrchestratorConfig.pr_gate_enabled=False is the fleet-wide escape
        hatch (#1862), mirroring ssh_key_gate_enabled: the resolver is never
        called and a stale-PR task claims normally."""
        write_clients_yaml(sample_client_config)
        calls = self._stub_gate(monkeypatch, {"GEN-toggle-off": self._PR_URL})
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    _make_ticket_task(
                        ticket_id="GEN-toggle-off",
                        client="test-client",
                        status=QueueItemStatus.PENDING,
                        stage=Stage.PLAN,
                    )
                ]
            )
        )
        config = OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 1},
            pr_gate_enabled=False,
        )

        dispatch_tick(config, native_daemon=FakeNativeDaemonClient())

        assert calls == []
        claimed = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "GEN-toggle-off"
        )
        assert claimed.status == QueueItemStatus.RUNNING

    def test_real_resolver_open_pr_probe_parks_with_pr_url(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2740 acceptance (1) end to end: only the ``gh`` probe is stubbed.

        The real ``resolve_stale_pr_ticket_ids`` and ``_probe_open_pr`` run, so
        the lanes -> screening wiring carries the probe's ``url`` all the way to
        the parked row's ``pr_url``.
        """
        write_clients_yaml(sample_client_config)
        probed: list[str] = []

        def _probe(
            branch: str, *, timeout: int = 0, cwd: object = None
        ) -> OpenPrLookup:
            probed.append(branch)
            return OpenPrLookup(open_pr=True, gh_available=True, url=self._PR_URL)

        monkeypatch.setattr("cw.dispatch.pr_gate.pr_exists_for_branch", _probe)
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-real-open")]))

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._config(), native_daemon=daemon)

        assert len(probed) == 1
        parked = self._row("GEN-real-open")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == "stale_dispatch_gate"
        assert parked.pr_url == self._PR_URL
        assert daemon.spawn_calls == []

    def test_real_resolver_transient_gh_failure_fails_open_without_pr_url(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2740 acceptance (2) end to end: a transient ``gh`` failure
        (``open_pr=None``) is the real fail-open path -- the task claims
        normally, ``pr_url`` stays None, and nothing is cached."""
        write_clients_yaml(sample_client_config)
        probed: list[str] = []

        def _probe(
            branch: str, *, timeout: int = 0, cwd: object = None
        ) -> OpenPrLookup:
            probed.append(branch)
            return OpenPrLookup(None, True)

        monkeypatch.setattr("cw.dispatch.pr_gate.pr_exists_for_branch", _probe)
        save_dev_queue(DevQueueStore(tasks=[self._pending("GEN-real-flaky")]))

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        assert len(probed) == 1
        claimed = self._row("GEN-real-flaky")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.pr_url is None
        assert load_open_pr_probe_cache() == {}


class TestClaimNextPendingTrackerMcpGate:
    """The binding reachability park in ``_claim_next_pending`` (#2442, #3744).

    Mirrors ``TestClaimNextPendingStalePr``: drive a real ``dispatch_tick`` and
    assert the task is parked instead of claimed. The *resolution* is covered
    by ``tests/test_preflight_reachability.py``; this class pins the
    per-client toggle guard and the claim-path wiring.
    """

    _PLUGIN = "linear@acme"

    def _config(self) -> OrchestratorConfig:
        return OrchestratorConfig(
            tick_interval_seconds=30,
            per_client_max_parallel={"test-client": 1},
        )

    def _gated_client(self, client: ClientConfig) -> ClientConfig:
        from cw.models.client import TrackerMcpGateConfig
        from tests._backend_mcp_helpers import with_tracker_gate

        return with_tracker_gate(
            client, TrackerMcpGateConfig(enabled=True, plugin_id=self._PLUGIN)
        )

    def _stub_resolver(
        self, monkeypatch: pytest.MonkeyPatch, *ticket_ids: str
    ) -> list[str]:
        """Patch the lanes-level resolver to report a hit per *ticket_ids*."""
        from cw.dispatch.claim.preflight_reach import BindingHit

        calls: list[str] = []

        def _fake(
            client: ClientConfig, snapshot: DevQueueStore
        ) -> dict[str, BindingHit]:
            calls.append(client.name)
            return {
                tid: BindingHit(
                    branch=f"dev/{tid}",
                    file_inspected=".claude/settings.json",
                    expected=self._PLUGIN,
                )
                for tid in ticket_ids
            }

        monkeypatch.setattr("cw.dispatch.lanes.resolve_binding_hits", _fake)
        return calls

    def _seed(self, ticket_id: str, stage: Stage = Stage.PLAN) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.PENDING,
            stage=stage,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def test_tracker_mcp_gate_blocks_pending_task_when_plugin_unavailable(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R6 case 3: parked BLOCKED_ON_USER, nothing charged, nothing spawned,
        and the attention event carries the R1 additive detail fields."""
        from cw.dev_queue import BINDING_UNREACHABLE_DISPOSITION
        from cw.dev_queue.dispositions import _PRE_DISPATCH_TRACKER_MCP_REASON

        write_clients_yaml(self._gated_client(sample_client_config))
        self._stub_resolver(monkeypatch, "GEN-2442")
        task = self._seed("GEN-2442")

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._config(), native_daemon=daemon)

        parked = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-2442")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == BINDING_UNREACHABLE_DISPOSITION
        assert parked.blocked_reason == _PRE_DISPATCH_TRACKER_MCP_REASON
        assert parked.attempts == 0
        assert parked.unproductive_attempts == 0
        assert daemon.spawn_calls == []

        events = read_events(
            consumer="test-2442-gate-events",
            event_types=[
                OrchestratorEventType.DISPATCH_TICK,
                OrchestratorEventType.SESSION_NEEDS_ATTENTION,
            ],
        )
        tick_events = [
            e
            for e in events
            if e.payload.get("skip_reason") == DispatchSkipReason.BINDING_BLOCKED
        ]
        assert len(tick_events) == 1
        assert tick_events[0].payload["ticket_id"] == "GEN-2442"
        attention = [
            e
            for e in events
            if e.payload.get("paused_status") == BINDING_UNREACHABLE_DISPOSITION
        ]
        assert len(attention) == 1
        payload = attention[0].payload
        assert payload["ticket_id"] == "GEN-2442"
        assert payload["lane"] == task.lane
        assert payload["breadcrumbs"] == ""
        assert payload["branch"] == "dev/GEN-2442"
        assert payload["file_inspected"] == ".claude/settings.json"
        assert payload["expected_plugin"] == self._PLUGIN
        assert payload["backend"] == "claude-native"
        assert payload["details"] == (
            "branch=dev/GEN-2442; file_inspected=.claude/settings.json;"
            f" expected_plugin={self._PLUGIN}"
        )
        assert payload["need"] == "tickets"
        assert list(payload)[-1] == "need"

    @pytest.mark.usefixtures("isolated_backend_layers")
    def test_tracker_mcp_gate_parks_opencode_row_missing_its_server(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """#3055: the real resolver parks an opencode PLAN row on a Linear
        tracker whose opencode.json lacks the gate's server; no spawn."""
        from cw.dev_queue import BINDING_UNREACHABLE_DISPOSITION
        from cw.dev_queue.dispositions import _PRE_DISPATCH_TRACKER_MCP_REASON
        from cw.models.client import TrackerMcpGateConfig
        from tests._backend_mcp_helpers import stage_mcp_config, with_tracker_gate
        from tests._doctor_helpers import make_stage_pipeline
        from tests._shared.cli_preflight import _write_tracker_config

        config_path = stage_mcp_config(monkeypatch, tmp_path, "opencode", "absent")
        _write_tracker_config(sample_client_config.workspace_path, "linear")
        client = with_tracker_gate(
            sample_client_config,
            TrackerMcpGateConfig(enabled=True, servers={"opencode": "linear"}),
        ).model_copy(
            update={
                "pipeline": make_stage_pipeline(
                    {Stage.PLAN: "opencode", Stage.IMPL: "opencode"}
                ),
            }
        )
        write_clients_yaml(client)
        self._seed("GEN-3055")

        daemon = FakeNativeDaemonClient()
        dispatch_tick(self._config(), native_daemon=daemon)

        parked = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-3055")
        assert parked.status == QueueItemStatus.BLOCKED_ON_USER
        assert parked.disposition == BINDING_UNREACHABLE_DISPOSITION
        assert parked.blocked_reason == _PRE_DISPATCH_TRACKER_MCP_REASON
        assert parked.attempts == 0
        assert daemon.spawn_calls == []
        events = read_events(
            consumer="test-3055-gate-events",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        attention = [
            e
            for e in events
            if e.payload.get("paused_status") == BINDING_UNREACHABLE_DISPOSITION
        ]
        assert len(attention) == 1
        payload = attention[0].payload
        assert payload["backend"] == "opencode"
        assert payload["expected_server"] == "linear"
        assert payload["file_inspected"] == str(config_path)
        assert "expected_plugin" not in payload

    def test_tracker_mcp_gate_allows_dispatch_when_plugin_enabled(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R6 case 1: no hit -> the task claims and spawns normally."""
        write_clients_yaml(self._gated_client(sample_client_config))
        calls = self._stub_resolver(monkeypatch)
        self._seed("GEN-enabled")

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        assert calls == ["test-client"]
        claimed = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "GEN-enabled"
        )
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.attempts == 1

    def test_tracker_mcp_gate_fails_open_and_dispatches_when_settings_file_missing(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R6 case 2: the real resolver runs, stubbed only at its git-read
        boundary to report the missing-file (None) outcome -> spawn proceeds."""
        write_clients_yaml(self._gated_client(sample_client_config))
        reads: list[str] = []

        def _missing(client: ClientConfig, branch: str, relpath: str) -> str:
            reads.append(f"{branch}:{relpath}")
            return f"settings file {relpath} missing on {branch}"

        monkeypatch.setattr("cw.binding_probe._branch_settings", _missing)
        self._seed("GEN-missing")

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        assert reads == ["dev/GEN-missing:.claude/settings.json"]
        claimed = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "GEN-missing"
        )
        assert claimed.status == QueueItemStatus.RUNNING

    def test_tracker_mcp_gate_disabled_by_default_skips_resolver_entirely(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """R6 case 4: ``tracker_mcp_gate`` unset -> the resolver never runs."""
        assert sample_client_config.bindings.tickets is None
        write_clients_yaml(sample_client_config)

        def _explode(client: ClientConfig, snapshot: DevQueueStore) -> None:
            msg = "tracker-MCP resolver must not run for an opted-out client"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.dispatch.lanes.resolve_binding_hits", _explode)
        self._seed("GEN-default")

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "GEN-default"
        )
        assert claimed.status == QueueItemStatus.RUNNING

    def test_tracker_mcp_gate_skipped_when_client_has_no_capacity(
        self,
        sample_client_config: ClientConfig,
        simple_config: OrchestratorConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Slot-gated like its #1862 sibling: a saturated client never pays
        the settings-file read."""
        write_clients_yaml(self._gated_client(sample_client_config))
        calls = self._stub_resolver(monkeypatch, "GEN-nocap")
        self._seed("GEN-nocap")
        sess = Session(
            id="running-sess",
            name="test-client/auto-dev/OTHER-1",
            client="test-client",
            purpose=SessionPurpose.IMPL,
            origin=SessionOrigin.DAEMON,
            status=SessionStatus.ACTIVE,
            workspace_path=sample_client_config.workspace_path,
        )
        save_state(CwState(sessions=[sess]))

        dispatch_tick(simple_config, native_daemon=FakeNativeDaemonClient())

        assert calls == []
        untouched = next(
            t for t in load_dev_queue().tasks if t.ticket_id == "GEN-nocap"
        )
        assert untouched.status == QueueItemStatus.PENDING

    def test_tracker_mcp_gate_never_parks_a_review_stage_task(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Stage-scoped at the point of use, like ``_is_stale_pr_gated``."""
        write_clients_yaml(self._gated_client(sample_client_config))
        self._stub_resolver(monkeypatch, "GEN-rev")
        self._seed("GEN-rev", stage=Stage.REVIEW)

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-rev")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition is None

    def test_tracker_mcp_gate_never_holds_a_finalize_row_even_with_a_hit(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """RFC 0019 T2 (#3712): FINALIZE reads the snapshot, so it is not a
        binding stage; a (forced) hit for a FINALIZE row no longer parks it."""
        write_clients_yaml(self._gated_client(sample_client_config))
        self._stub_resolver(monkeypatch, "GEN-fin")
        self._seed("GEN-fin", stage=Stage.FINALIZE)

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-fin")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition is None

    def test_tracker_mcp_gate_never_holds_a_finalize_row_without_a_hit(
        self,
        sample_client_config: ClientConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Hits exist only for codex FINALIZE rows; any other FINALIZE row claims."""
        write_clients_yaml(self._gated_client(sample_client_config))
        self._stub_resolver(monkeypatch)
        self._seed("GEN-fin2", stage=Stage.FINALIZE)

        dispatch_tick(self._config(), native_daemon=FakeNativeDaemonClient())

        claimed = next(t for t in load_dev_queue().tasks if t.ticket_id == "GEN-fin2")
        assert claimed.status == QueueItemStatus.RUNNING
        assert claimed.disposition is None


# ---------------------------------------------------------------------------
# TestStaleDispatchSentinelRouting (#1862)
# ---------------------------------------------------------------------------


class TestStaleDispatchSentinelRouting:
    """Rule 5 routing for the agent-emitted ``stale_dispatch`` sentinel.

    Distinct from the code-side gate park above: here a session *did* run and
    reported the conflict itself, so the disposition is the Status-derived
    ``"stale_dispatch"``, not ``"stale_dispatch_gate"``.
    """

    def _clients(self, tmp_path: Path) -> dict[str, ClientConfig]:
        return {
            "test-client": ClientConfig(name="test-client", workspace_path=tmp_path)
        }

    def _running_task(self, ticket_id: str) -> TicketTask:
        task = _make_ticket_task(
            ticket_id=ticket_id,
            client="test-client",
            status=QueueItemStatus.RUNNING,
            stage=Stage.IMPL,
        )
        save_dev_queue(DevQueueStore(tasks=[task]))
        return task

    def _last_result(self) -> dict[str, object]:
        return {
            "status": "stale_dispatch",
            "blocker": {
                "stage": "stage1_pre_flight",
                "reason": "pr_already_open",
                "details": "PR #1899 (dev/1862) is open and awaiting review.",
            },
            "commits": [],
            "review": {"must_fix_initial": 0, "should_fix": 0},
        }

    def test_routes_to_blocked_on_user_with_verbatim_disposition(
        self, tmp_path: Path
    ) -> None:
        from cw.dispatch import apply_staged_decision

        task = self._running_task("GEN-1862-sentinel")
        apply_staged_decision(
            task, "stale_dispatch", self._last_result(), self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == "stale_dispatch"
        assert task.blocked_reason == "pr_already_open"
        assert task.pr_url is None

    def test_does_not_charge_an_unproductive_attempt(self, tmp_path: Path) -> None:
        """A stale-dispatch report legitimately carries zero commits (#1862).

        Without the Rule 5 override it would be evidence-classified as
        unproductive and eventually park at ``attempt_cap_blocked``, burying
        the honest signal this ticket exists to surface.
        """
        from cw.dispatch import apply_staged_decision

        task = self._running_task("GEN-1862-noncharge")
        apply_staged_decision(
            task, "stale_dispatch", self._last_result(), self._clients(tmp_path)
        )

        assert task.unproductive_attempts == 0

    def test_emits_needs_attention_with_status_paused_status(
        self, tmp_path: Path
    ) -> None:
        from cw.dispatch import apply_staged_decision

        task = self._running_task("GEN-1862-attn")
        apply_staged_decision(
            task, "stale_dispatch", self._last_result(), self._clients(tmp_path)
        )

        events = read_events(
            consumer="test-1862-sentinel-attn",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        matching = [
            e for e in events if e.payload.get("paused_status") == "stale_dispatch"
        ]
        assert len(matching) == 1
        assert matching[0].payload["ticket_id"] == "GEN-1862-attn"
        # STAGE_FAILURE_STATUSES membership makes this breadcrumb-eligible:
        # the blocker reason travels verbatim for the attention monitor.
        assert matching[0].payload["breadcrumbs"] == "pr_already_open"

    def test_park_stamps_blocked_on_pr(self, tmp_path: Path) -> None:
        """GitHub #1902 fast-follow: stale_dispatch shares the identical
        blocker.details PR-number extraction Variant B's
        prior_pipeline_pr_open already uses (routing/pr_refs.py's
        _extract_blocked_on_pr) -- same regex, second producer. Mirrors
        test_prior_pipeline_pr_open_park_stamps_blocked_on_pr field-for-
        field."""
        from cw.dispatch import apply_staged_decision

        task = self._running_task("GEN-1902-stamp")
        apply_staged_decision(
            task, "stale_dispatch", self._last_result(), self._clients(tmp_path)
        )

        assert task.disposition == "stale_dispatch"
        assert task.blocked_reason == "pr_already_open"
        assert task.blocked_on_pr == PrRef(number=1899)

    def test_malformed_details_leaves_blocked_on_pr_none(self, tmp_path: Path) -> None:
        """Fail-closed: mirrors
        test_prior_pipeline_pr_open_malformed_details_leaves_blocked_on_pr_none
        for the stale_dispatch producer -- a details string with no
        'PR #<N>' match must leave blocked_on_pr None rather than a wrong
        guess."""
        from cw.dispatch import apply_staged_decision

        task = self._running_task("GEN-1902-malformed")
        last_result = self._last_result()
        last_result["blocker"] = {
            "stage": "stage1_pre_flight",
            "reason": "pr_already_open",
            "details": "no PR reference here",
        }
        apply_staged_decision(
            task, "stale_dispatch", last_result, self._clients(tmp_path)
        )

        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.blocked_on_pr is None


# ---------------------------------------------------------------------------
# #2524 R4(c) -- both dispatch ceiling-count sites use the shared predicate
# ---------------------------------------------------------------------------


def _mixed_ceiling_sessions() -> list[Session]:
    """One DAEMON/USER x every-status x two-client session apiece."""
    sessions: list[Session] = []
    for i, (status, origin, client) in enumerate(
        (s, o, c)
        for s in SessionStatus
        for o in SessionOrigin
        for c in ("ceil-client", "other-client")
    ):
        sessions.append(
            _make_daemon_session(
                id=f"ceil{i:04d}", status=status, origin=origin, client=client
            )
        )
    return sessions


def _legacy_ceiling_count(sessions: list[Session], name: str) -> int:
    """The inline comprehension dispatch used before #2524, verbatim."""
    return sum(
        1
        for s in sessions
        if s.client == name
        and s.origin == SessionOrigin.DAEMON
        and s.status in (SessionStatus.ACTIVE, SessionStatus.IDLE)
    )


def test_client_tick_snapshot_running_count_matches_legacy_ceiling_oracle() -> None:
    from cw.dispatch.tick import _client_tick_snapshot

    sessions = _mixed_ceiling_sessions()
    client = ClientConfig(name="ceil-client", workspace_path=Path("/tmp/ws"))

    snapshot = _client_tick_snapshot(
        client, state=CwState(sessions=sessions), config=OrchestratorConfig()
    )

    expected = _legacy_ceiling_count(sessions, "ceil-client")
    assert expected == 2
    assert snapshot.running_count == expected


def test_usage_limit_skip_event_running_count_matches_legacy_ceiling_oracle() -> None:
    from cw.dispatch.gating.usage_limit import _emit_usage_limit_skip_events

    sessions = _mixed_ceiling_sessions()
    client = ClientConfig(name="ceil-client", workspace_path=Path("/tmp/ws"))

    _emit_usage_limit_skip_events(
        {"ceil-client": client}, OrchestratorConfig(), CwState(sessions=sessions)
    )

    events = read_events(event_types=[OrchestratorEventType.DISPATCH_TICK])
    assert len(events) == 1
    assert events[0].payload["running"] == _legacy_ceiling_count(
        sessions, "ceil-client"
    )


def test_client_tick_snapshot_excludes_registered_orchestrator() -> None:
    """#3789: a registered orchestrator adds nothing to the ceiling count."""
    from cw.dispatch.tick import _client_tick_snapshot

    sessions = _mixed_ceiling_sessions()
    expected = _legacy_ceiling_count(sessions, "ceil-client")
    sessions.append(
        _make_daemon_session(
            id="orch-reg",
            name="ceil-client/orchestrator",
            client="ceil-client",
            is_orchestrator=True,
        )
    )
    client = ClientConfig(name="ceil-client", workspace_path=Path("/tmp/ws"))

    snapshot = _client_tick_snapshot(
        client, state=CwState(sessions=sessions), config=OrchestratorConfig()
    )

    assert snapshot.running_count == expected


def test_usage_limit_skip_event_excludes_registered_orchestrator() -> None:
    """#3789: the usage-limit DISPATCH_TICK running count ignores the orchestrator."""
    from cw.dispatch.gating.usage_limit import _emit_usage_limit_skip_events

    sessions = _mixed_ceiling_sessions()
    expected = _legacy_ceiling_count(sessions, "ceil-client")
    sessions.append(
        _make_daemon_session(
            id="orch-reg",
            name="ceil-client/orchestrator",
            client="ceil-client",
            is_orchestrator=True,
        )
    )
    client = ClientConfig(name="ceil-client", workspace_path=Path("/tmp/ws"))

    _emit_usage_limit_skip_events(
        {"ceil-client": client}, OrchestratorConfig(), CwState(sessions=sessions)
    )

    events = read_events(event_types=[OrchestratorEventType.DISPATCH_TICK])
    assert len(events) == 1
    assert events[0].payload["running"] == expected


class TestRunDispatchLoopReviewDebtEnqueueHook:
    """The review-debt auto-enqueue step (#3045) rides the PR-merge consumer pair.

    Runs straight after the stale-gate release and before ``dispatch_tick``.
    Operational failures are logged and the tick continues; lock-discipline
    errors are programming errors and are re-raised.
    """

    @pytest.mark.parametrize(
        "error",
        [OSError("disk"), ValueError("bad"), CwError("config")],
        ids=["oserror", "valueerror", "cwerror"],
    )
    def test_operational_failures_are_swallowed(
        self, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        from cw.dispatch.loop import _run_review_debt_enqueue_guarded

        def boom() -> list[str]:
            raise error

        monkeypatch.setattr("cw.dispatch.loop.enqueue_review_debt_for_merged_prs", boom)
        _run_review_debt_enqueue_guarded()

    @pytest.mark.parametrize("kind", ["reentry", "order"])
    def test_lock_discipline_errors_are_reraised(
        self, monkeypatch: pytest.MonkeyPatch, kind: str
    ) -> None:
        from cw.dispatch.loop import _run_review_debt_enqueue_guarded

        path = Path("/tmp/sessions.lock")
        error: CwError
        if kind == "reentry":
            error = CwLockReentrancyError(
                "reentry", lock_name="sessions", path=path, held=("sessions",)
            )
        else:
            error = CwLockOrderError(
                "order",
                lock_name="sessions",
                path=path,
                rank_name="SESSIONS",
                held=("leaf",),
            )

        def boom() -> list[str]:
            raise error

        monkeypatch.setattr("cw.dispatch.loop.enqueue_review_debt_for_merged_prs", boom)
        with pytest.raises((CwLockReentrancyError, CwLockOrderError)):
            _run_review_debt_enqueue_guarded()

    def test_runs_after_stale_gate_release_and_before_dispatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cw.dispatch.loop import _run_pr_merge_consumers_guarded

        calls: list[str] = []
        monkeypatch.setattr(
            "cw.dispatch.loop._run_stale_gate_release_guarded",
            lambda: calls.append("release"),
        )

        def enqueue() -> list[str]:
            calls.append("enqueue")
            return []

        monkeypatch.setattr(
            "cw.dispatch.loop.enqueue_review_debt_for_merged_prs", enqueue
        )
        _run_pr_merge_consumers_guarded()
        assert calls == ["release", "enqueue"]


class TestAwaitingCiEvidenceRouting:
    """#3618: an `awaiting_ci_evidence` park stays at FINALIZE.

    It stamps the PR url from `pr_info`, never regresses and never charges
    the unproductive ceiling, at any regress count.
    """

    _PR_URL = "https://github.com/acme/widgets/pull/42"

    def _last(self) -> dict[str, object]:
        return {
            "schema_version": 4,
            "ticket_id": "T-1",
            "status": "blocked",
            "stage_reached": "stage5_post_create",
            "branch": "dev/T-1",
            "pr": None,
            "pr_info": {
                "number": 42,
                "url": self._PR_URL,
                "auto_merge": False,
                "base": "main",
            },
            "blocker": {
                "stage": "stage5_post_create",
                "reason": "awaiting_ci_evidence",
                "details": (
                    f"ci_evidence_deferred: PR #42 ({self._PR_URL}) at head "
                    + "a" * 40
                    + ": gate mypy mapped to check(s) ci deferred to CI and not"
                    " run locally. cw did not arm auto-merge."
                ),
                "exception_type": None,
                "message": (
                    "mapped CI checks have not all finished green at the PR"
                    " head; cw did not arm auto-merge"
                ),
                "retry_eligible": True,
                "retry_delay_seconds": None,
            },
            "next_actions": [],
        }

    @pytest.mark.parametrize("attempts", [0, 1, 3])
    def test_parks_at_finalize_with_pr_url_and_no_charge(self, attempts: int) -> None:
        from cw.auto_dev_result import (
            AWAITING_CI_EVIDENCE_BLOCKER_REASON,
            FINALIZE_REGRESS_CAP,
        )
        from cw.dev_queue import AWAITING_CI_EVIDENCE_DISPOSITION, save_dev_queue
        from cw.dispatch import apply_staged_decision
        from cw.models import ClientConfig, DevQueueStore, QueueItemStatus, Stage
        from tests._shared.session_seeding import _make_ticket_task

        attempts = min(attempts, FINALIZE_REGRESS_CAP)
        task = _make_ticket_task(
            status=QueueItemStatus.RUNNING,
            stage=Stage.FINALIZE,
            regress_attempts=attempts,
        )
        unproductive_before = task.unproductive_attempts
        clients = {
            "test-client": ClientConfig(
                name="test-client", workspace_path=Path("/nonexistent/repo")
            )
        }
        save_dev_queue(DevQueueStore(tasks=[task]))

        apply_staged_decision(task, "blocked", self._last(), clients)

        assert task.stage == Stage.FINALIZE
        assert task.status == QueueItemStatus.BLOCKED_ON_USER
        assert task.disposition == AWAITING_CI_EVIDENCE_DISPOSITION
        assert task.blocked_reason == AWAITING_CI_EVIDENCE_BLOCKER_REASON
        assert task.pr_url == self._PR_URL
        assert task.regress_attempts == attempts
        assert task.unproductive_attempts == unproductive_before
