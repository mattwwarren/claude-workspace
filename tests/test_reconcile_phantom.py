"""Unit tests for cw.reconcile.phantom.

Phantom (dead-surface) sweep: detect/act candidates, crash-complete vs
sentinel-salvage routing, dirty/clean worktree routing, and phantom_reverted
events.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import freezegun
import pytest

from cw.auto_dev_result import (
    AutoDevResult,
)
from cw.config import (
    load_state,
    save_state,
)
from cw.dev_queue import load_dev_queue, save_dev_queue
from cw.events import read_events
from cw.models import (
    DEFAULT_LANE,
    ClientConfig,
    CompletionReason,
    CwState,
    DevQueueStore,
    OrchestratorConfig,
    OrchestratorEventType,
    PendingFixDispatch,
    QueueItemStatus,
    ReapPolicy,
    ReapReason,
    Session,
    SessionPurpose,
    SessionStatus,
    Stage,
    TicketTask,
    UsageLimitAct,
)
from cw.native_daemon import FakeNativeDaemonClient
from cw.reconcile import (
    _SILENTLY_IDLE_REASON,
    SPAWN_GRACE_SECONDS,
    TRANSCRIPT_LIVENESS_WINDOW_SECONDS,
    _has_terminal_sentinel,
    reconcile,
)
from cw.reconcile._shared import (
    _SENTINEL_STAGE_MISMATCH_REFUSED_REASON,
    SENTINEL_STAGE_MISMATCH_DEAD_SESSION_REASON,
)
from cw.reconcile.deferred import DeferredReconcileJobs, run_post_lock_jobs
from cw.reconcile.phantom import _detect_phantom_candidates
from cw.reconcile.phantom._detect import (
    _classify_before_dirty_check,
    _needs_dirty_check,
    _PreDirtyOutcome,
)
from cw.worktree import OnBranch

if TYPE_CHECKING:
    from collections.abc import Callable

    from cw.reconcile import ProposedAction

from tests._clients_yaml import staged_client, write_clients_yaml
from tests._dirty_check_helpers import checks_with, detect_phantom_prefetched
from tests._reconcile_helpers import (
    PROVIDER_OVERLOAD_TEXT,
    SCOPE_GUARD_FILES,
    SCOPE_GUARD_LINES,
    _attention_events,
    _auto_config,
    _blocked_result_payload,
    _client_with_lane,
    _failing_record_event,
    _inflate_scope,
    _make_pending_fix_dispatch,
    _make_stale_base_repo,
    _make_terminal_payload,
    _mk_headless_daemon_session,
    _mk_phantom_daemon_session,
    _mk_session,
    _notification_record,
    _shipped_salvage_payload,
    _stage_complete_payload,
    _state_queue_snapshot,
    _ul_record,
    _write_idle_transcript_with_text,
    _write_salvage_transcript,
    _write_transcript_records,
    call_and_drain,
    stub_worktree_probe,
)


def test_reconcile_crashed_phantom_salvages_shipped_sentinel(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom (surface gone) session that shipped → COMPLETED, not re-dispatched."""
    home = Path.home()
    worktree = tmp_path / "wt-crash"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    # Past the spawn grace window but well under the headless budget, so the
    # timeout sweep ignores it and the crashed-phantom sweep handles it.
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        "salv-crash", worktree, started_at, surface_ref="gone-ref"
    )
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "salv-crash"
    _write_salvage_transcript(
        home, worktree, "claude-uuid-5", payload, surface_ref="gone-ref"
    )
    # A second, genuinely-live session keeps the daemon roster non-empty so the
    # transient-outage guard does not trip (it would otherwise abort reconcile
    # when native_live is empty). Its ref IS in the live set, so it is not a
    # phantom; only "gone-ref" is.
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="salv-crash",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="salv-crash",
                )
            ]
        )
    )

    # Only "live-ref" is live → "gone-ref" is a phantom; non-empty roster
    # keeps the outage guard from tripping.
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        report = reconcile()

    assert "salv-crash" not in report.reverted_ticket_ids
    reloaded = next(s for s in load_state().sessions if s.id == "salv-crash")
    assert reloaded.status == SessionStatus.COMPLETED
    assert reloaded.completed_reason == CompletionReason.NORMAL
    assert reloaded.last_result is not None
    assert reloaded.last_result["status"] == "shipped"
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "salv-crash")
    assert task.status == QueueItemStatus.COMPLETED


def test_reconcile_phantom_routes_stage_complete_advance_sentinel(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom (surface gone) session that emitted stage_complete → advance, not revert.

    GitHub #716/#724: a staged worker finishes a stage, emits stage_complete,
    and exits (the staged engine spawns a fresh worker per stage). Because
    stage_complete is NOT in SALVAGE_TERMINAL_STATUSES, terminal salvage skipped
    it and the phantom path reverted RUNNING→PENDING with the stage UNCHANGED —
    so the next dispatch re-ran the SAME stage (the ~21-26 min/stage timeout tax).
    The fix routes the emitted advance sentinel through apply_staged_decision so
    the stage advances (IMPL→REVIEW) instead of being reverted as a crash.
    """
    home = Path.home()
    worktree = tmp_path / "wt-stage"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    # Past the spawn grace window but well under the headless budget, so the
    # timeout sweep ignores it and the crashed-phantom sweep handles it.
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        "salv-stage", worktree, started_at, surface_ref="gone-ref"
    )
    payload = _stage_complete_payload()
    payload["ticket_id"] = "salv-stage"
    _write_salvage_transcript(
        home, worktree, "claude-uuid-stage", payload, surface_ref="gone-ref"
    )
    # Keep the daemon roster non-empty so the transient-outage guard does not trip.
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    # apply_staged_decision needs a pipeline to advance IMPL→REVIEW.
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="salv-stage",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="salv-stage",
                    stage=Stage.IMPL,
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        report = reconcile()

    # NOT reverted (the bug re-ran the same stage); session completed normally.
    assert "salv-stage" not in report.reverted_ticket_ids
    reloaded = next(s for s in load_state().sessions if s.id == "salv-stage")
    assert reloaded.status == SessionStatus.COMPLETED
    assert reloaded.completed_reason == CompletionReason.NORMAL
    assert reloaded.last_result is not None
    assert reloaded.last_result["status"] == "stage_complete"
    # The decisive assertion: the stage ADVANCED IMPL→REVIEW (was stuck at IMPL).
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "salv-stage")
    assert task.stage == Stage.REVIEW
    assert task.status == QueueItemStatus.PENDING
    assert task.session_id is None


def test_reconcile_phantom_routes_tool_result_emitted_sentinel(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom whose stage_complete sentinel was emitted via Bash tool_result.

    GitHub #731 (#722 dogfood): a worker that emits the sentinel with
    ``cat <<EOF`` lands the frame in a tool_result (stdout) block, not assistant
    text. The transcript scanners must find it there — otherwise neither the
    #716 phantom-advance nor the idle ROUTE_EMITTED_SENTINEL path can route it,
    and the stage stalls. Reproduces #722; fails before the #731 scan fix.
    """
    home = Path.home()
    worktree = tmp_path / "wt-toolres"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        "salv-toolres", worktree, started_at, surface_ref="gone-ref"
    )
    payload = _stage_complete_payload()
    payload["ticket_id"] = "salv-toolres"
    _write_salvage_transcript(
        home,
        worktree,
        "claude-uuid-toolres",
        payload,
        surface_ref="gone-ref",
        emit_via="tool_result",
    )
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="salv-toolres",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="salv-toolres",
                    stage=Stage.IMPL,
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        report = reconcile()

    assert "salv-toolres" not in report.reverted_ticket_ids
    reloaded = next(s for s in load_state().sessions if s.id == "salv-toolres")
    assert reloaded.status == SessionStatus.COMPLETED
    assert reloaded.completed_reason == CompletionReason.NORMAL
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "salv-toolres")
    assert task.stage == Stage.REVIEW
    assert task.status == QueueItemStatus.PENDING


def test_reconcile_phantom_non_advance_sentinel_not_routed(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom with a non-advance sentinel (blocked) must NOT be routed as advance.

    Guards the #716 fix's status filter: only INTERMEDIATE_ADVANCE_STATUSES
    (stage_complete) advance the stage. A `blocked` sentinel is neither terminal
    salvage nor an advance, so it falls through to the crash path (BLOCKED_ON_USER
    under the default signal_only policy) — it must never silently advance.
    """
    home = Path.home()
    worktree = tmp_path / "wt-blocked"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        "salv-blocked", worktree, started_at, surface_ref="gone-ref"
    )
    payload = _stage_complete_payload()
    payload["status"] = "blocked"
    payload["ticket_id"] = "salv-blocked"
    payload["blocker"] = {
        "stage": "stage2_impl",
        "reason": "impl_failed",
        "details": "tests failed twice",
    }
    _write_salvage_transcript(
        home, worktree, "claude-uuid-blocked", payload, surface_ref="gone-ref"
    )
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="salv-blocked",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="salv-blocked",
                    stage=Stage.IMPL,
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        reconcile()

    # Stage NOT advanced (the routed path's status filter rejected `blocked`).
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "salv-blocked")
    assert task.stage == Stage.IMPL
    assert task.status == QueueItemStatus.BLOCKED_ON_USER


def test_reconcile_phantom_stage_mismatch_does_not_orphan_task_or_complete_session(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stale phantom-routed sentinel must not orphan the task or complete the
    session (GitHub #1019, the #986 incident reproduced via the phantom path).

    Same shape as ``test_reconcile_phantom_routes_stage_complete_advance_sentinel``
    (a phantom worker's transcript carries a stage_complete/stage2_impl advance
    sentinel), except the task's row has already advanced to REVIEW by the time
    the late/replayed sentinel is discovered. Pre-#1019 this would silently
    complete the session and leave the task's stage untouched but the session
    torn down -- a task with no owning live session and no route recorded. The
    guard must refuse: task stays exactly as it was, session is NOT completed,
    and SENTINEL_STAGE_MISMATCH is emitted.
    """
    home = Path.home()
    worktree = tmp_path / "wt-mismatch"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        "salv-mismatch", worktree, started_at, surface_ref="gone-ref"
    )
    payload = _stage_complete_payload()  # stage_reached="stage2_impl" (IMPL)
    payload["ticket_id"] = "salv-mismatch"
    _write_salvage_transcript(
        home, worktree, "claude-uuid-mismatch", payload, surface_ref="gone-ref"
    )
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="salv-mismatch",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="salv-mismatch",
                    # Row already advanced past IMPL by the time this stale
                    # IMPL-leg sentinel is discovered -- the #986 shape.
                    stage=Stage.REVIEW,
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        reconcile()

    # Task untouched: still RUNNING at REVIEW, no disposition stamped.
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "salv-mismatch")
    assert task.stage == Stage.REVIEW
    assert task.status == QueueItemStatus.RUNNING
    assert task.disposition is None

    # Session NOT completed/torn down -- the refusal must not orphan it.
    reloaded = next(s for s in load_state().sessions if s.id == "salv-mismatch")
    assert reloaded.status != SessionStatus.COMPLETED

    mismatch_events = read_events(
        consumer="test-salv-mismatch-sentinel-stage-mismatch",
        event_types=[OrchestratorEventType.SENTINEL_STAGE_MISMATCH],
    )
    assert any(e.payload.get("ticket_id") == "salv-mismatch" for e in mismatch_events)


def test_reconcile_phantom_race_already_failed_task_completes_session_via_door(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitHub #1189/#2140: a task raced to FAILED by a concurrent caller before
    the phantom sweep's own lookup runs (the R3(a) lookup-miss race) is a
    ``task_already_terminal`` outcome, not a literal stage mismatch -- since
    #2140, that completes the now-leaked session through the RFC 0012 door
    instead of leaving it stranded (#1189's original assertion, superseded by
    #2140's fix: see the ticket's investigation finding for why leaving it
    stranded here is itself a silent, default-config orphan under
    ``ReapPolicy.SIGNAL_ONLY``).

    Same shape as ``test_reconcile_phantom_stage_mismatch_does_not_orphan_
    task_or_complete_session`` (a phantom worker's transcript carries a
    stage_complete/stage2_impl advance sentinel), except the dev-queue task
    has already been landed FAILED/abandoned for this same ticket/session.
    Unlike the stage-mismatch sibling, no SENTINEL_STAGE_MISMATCH event
    fires: the race-miss return happens inside _apply_sentinel_to_task's
    lookup loop, before any delegation to dispatch.py's
    apply_staged_decision/_route_staged_decision, which is the only emitter
    of that event type.
    """
    home = Path.home()
    worktree = tmp_path / "wt-race"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        "salv-race", worktree, started_at, surface_ref="gone-ref"
    )
    payload = _stage_complete_payload()
    payload["ticket_id"] = "salv-race"
    _write_salvage_transcript(
        home, worktree, "claude-uuid-race", payload, surface_ref="gone-ref"
    )
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="salv-race",
                    client="client-a",
                    # Already raced to terminal FAILED by a concurrent caller
                    # before this sweep's own lookup runs.
                    status=QueueItemStatus.FAILED,
                    session_id="salv-race",
                    stage=Stage.IMPL,
                    disposition="abandoned",
                )
            ]
        )
    )

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        reconcile()

    # Task untouched: still FAILED/abandoned -- this arm never writes to the
    # dev queue, only to the session.
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "salv-race")
    assert task.status == QueueItemStatus.FAILED
    assert task.disposition == "abandoned"

    # Session completed through the door instead of stranded (#2140).
    from cw.models import LastResultSource

    reloaded = next(s for s in load_state().sessions if s.id == "salv-race")
    assert reloaded.status == SessionStatus.COMPLETED
    assert reloaded.last_result_source == LastResultSource.SALVAGE_TRANSCRIPT
    assert reloaded.reap_reason == ReapReason.PHANTOM_SURFACE

    mismatch_events = read_events(
        consumer="test-salv-race-sentinel-stage-mismatch",
        event_types=[OrchestratorEventType.SENTINEL_STAGE_MISMATCH],
    )
    assert mismatch_events == []


def test_phantom_reverted_event_emitted_with_dirty_worktree(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DAEMON phantom revert emits session.phantom_reverted with worktree_dirty=True.

    Uses worktree_path (not session.branch) for dirty detection — DAEMON sessions
    always have branch=None in production (GitHub issue #421).
    """
    wt_path = tmp_path / "wt-pd"
    sess = _mk_session("phantom-dirty", "dead-ref")
    sess.name = "client-a/auto-dev/TICK-PD"
    sess.branch = None  # DAEMON sessions always have branch=None in production
    sess.worktree_path = wt_path
    save_state(CwState(sessions=[sess]))

    task = TicketTask(
        ticket_id="TICK-PD",
        client="client-a",
        status=QueueItemStatus.RUNNING,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Hermetic gh: the reconcile() pre-pass must not shell out to a real gh
    # binary (absent/misconfigured hosts would route the ticket to gh_blocked
    # and mask the phantom disposition under test).
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/TICK-PD"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )

    reconcile()

    events = read_events(
        consumer="test-phantom-dirty",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    p = events[0].payload
    assert p["session_id"] == "phantom-dirty"
    assert p["ticket_id"] == "TICK-PD"
    assert p["client"] == "client-a"
    assert p["worktree_dirty"] is True
    assert p["worktree_dirty_reason"] == "2 uncommitted path(s)"
    assert p["worktree_path"] == str(wt_path)
    assert events[0].correlation_id == "TICK-PD"


def test_phantom_reverted_event_emitted_with_clean_worktree(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DAEMON phantom revert emits session.phantom_reverted with dirty=False.

    Uses worktree_path (not session.branch) for dirty detection — DAEMON sessions
    always have branch=None in production (GitHub issue #421).
    """
    wt_path = tmp_path / "wt-pc"
    sess = _mk_session("phantom-clean", "dead-ref-2")
    sess.name = "client-a/auto-dev/TICK-PC"
    sess.branch = None  # DAEMON sessions always have branch=None in production
    sess.worktree_path = wt_path
    save_state(CwState(sessions=[sess]))

    task = TicketTask(
        ticket_id="TICK-PC",
        client="client-a",
        status=QueueItemStatus.RUNNING,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Hermetic gh: the reconcile() pre-pass must not shell out to a real gh
    # binary (absent/misconfigured hosts would route the ticket to gh_blocked
    # and mask the phantom disposition under test).
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/TICK-PC"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: None,
    )
    monkeypatch.setattr("cw.reconcile.core.load_orchestrator_config", _auto_config)

    reconcile()

    events = read_events(
        consumer="test-phantom-clean",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    p = events[0].payload
    assert p["session_id"] == "phantom-clean"
    assert p["ticket_id"] == "TICK-PC"
    assert p["client"] == "client-a"
    assert p["worktree_dirty"] is False
    assert p["worktree_dirty_reason"] is None
    assert p["worktree_path"] == str(wt_path)
    assert events[0].correlation_id == "TICK-PC"


def test_phantom_reverted_not_emitted_for_user_origin(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ticketless phantom emits no task revert."""
    sess = _mk_session("phantom-user", "dead-ref-3")
    save_state(CwState(sessions=[sess]))
    save_dev_queue(DevQueueStore(tasks=[]))

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )

    reconcile()

    events = read_events(
        consumer="test-phantom-user-origin",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 0


# ---------------------------------------------------------------------------
# GitHub issue #421 — phantom-sweep dirty-worktree routing tests
# ---------------------------------------------------------------------------


def test_phantom_dirty_worktree_routes_to_blocked_on_user(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DAEMON session with branch=None but worktree_path set, dirty worktree
    routes task to BLOCKED_ON_USER, not PENDING.

    This test MUST use worktree_path for dirtiness, NOT session.branch.
    Asserts session.branch is None so the test fails if impl reads session.branch.
    """
    wt_path = tmp_path / "wt-421-dirty"
    sess = _mk_session("phantom-421-dirty", "dead-ref-421")
    sess.name = "client-a/auto-dev/TICK-421D"
    sess.branch = None  # Always None on DAEMON sessions — impl must NOT use this
    sess.worktree_path = wt_path
    save_state(CwState(sessions=[sess]))

    task = TicketTask(
        ticket_id="TICK-421D",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-421-dirty",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/TICK-421D"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )

    report = reconcile()

    # Dirty phantom → BLOCKED_ON_USER, NOT PENDING
    store = load_dev_queue()
    updated_task = next(t for t in store.tasks if t.ticket_id == "TICK-421D")
    assert updated_task.status == QueueItemStatus.BLOCKED_ON_USER
    assert updated_task.session_id is None  # session stamp cleared

    # BLOCKED_ON_USER ticket must NOT appear in reverted_ticket_ids
    assert "TICK-421D" not in report.reverted_ticket_ids

    # Assert branch was never consulted (it's None, impl must use worktree_path)
    state = load_state()
    matching = [s for s in state.sessions if s.id == "phantom-421-dirty"]
    assert matching, "session should still be in state after reap"
    # (session is COMPLETED/CRASHED after phantom reap, branch is still None)
    assert matching[0].branch is None


def test_phantom_clean_worktree_routes_to_pending(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DAEMON session with branch=None and clean worktree routes task to PENDING."""
    wt_path = tmp_path / "wt-421-clean"
    sess = _mk_session("phantom-421-clean", "dead-ref-421c")
    sess.name = "client-a/auto-dev/TICK-421C"
    sess.branch = None
    sess.worktree_path = wt_path
    save_state(CwState(sessions=[sess]))

    task = TicketTask(
        ticket_id="TICK-421C",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-421-clean",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Hermetic gh: the reconcile() pre-pass must not shell out to a real gh
    # binary (absent/misconfigured hosts would route the ticket to gh_blocked
    # and mask the phantom disposition under test).
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/TICK-421C"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: None,
    )
    monkeypatch.setattr("cw.reconcile.core.load_orchestrator_config", _auto_config)

    report = reconcile()

    # Clean phantom → PENDING for retry
    store = load_dev_queue()
    updated_task = next(t for t in store.tasks if t.ticket_id == "TICK-421C")
    assert updated_task.status == QueueItemStatus.PENDING
    assert updated_task.session_id is None

    # Clean-reverted ticket appears in reverted_ticket_ids
    assert "TICK-421C" in report.reverted_ticket_ids


def test_dirty_phantom_task_not_re_claimable(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After dirty phantom routes to BLOCKED_ON_USER, task stays invisible to dispatch.

    BLOCKED_ON_USER tasks are not claimed by _claim_next_pending (it only
    claims PENDING tasks), so the dirty worktree is not re-dispatched.
    """
    wt_path = tmp_path / "wt-421-nore"
    sess = _mk_session("phantom-421-nore", "dead-ref-421n")
    sess.name = "client-a/auto-dev/TICK-421N"
    sess.branch = None
    sess.worktree_path = wt_path
    save_state(CwState(sessions=[sess]))

    task = TicketTask(
        ticket_id="TICK-421N",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-421-nore",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Hermetic gh: the reconcile() pre-pass must not shell out to a real gh
    # binary (absent/misconfigured hosts would route the ticket to gh_blocked
    # and mask the phantom disposition under test).
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/TICK-421N"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )

    reconcile()

    # Task is BLOCKED_ON_USER — a subsequent reconcile should not touch it
    reconcile()

    store = load_dev_queue()
    updated_task = next(t for t in store.tasks if t.ticket_id == "TICK-421N")
    assert updated_task.status == QueueItemStatus.BLOCKED_ON_USER


def test_phantom_reverted_event_carries_queue_status_blocked(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SESSION_PHANTOM_REVERTED event: queue_status='blocked_on_user' for dirty."""
    wt_dirty = tmp_path / "wt-qs-dirty"
    sess_d = _mk_session("phantom-qs-d", "dead-qs-d")
    sess_d.name = "client-a/auto-dev/TICK-QSD"
    sess_d.branch = None
    sess_d.worktree_path = wt_dirty
    save_state(CwState(sessions=[sess_d]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="TICK-QSD",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                )
            ]
        )
    )
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Hermetic gh: the reconcile() pre-pass must not shell out to a real gh
    # binary (absent/misconfigured hosts would route the ticket to gh_blocked
    # and mask the phantom disposition under test).
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/TICK-QSD"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: "2 uncommitted path(s)",
    )
    reconcile()

    events = read_events(
        consumer="test-qs-dirty",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    assert events[0].payload["queue_status"] == "blocked_on_user"


def test_phantom_reverted_event_carries_queue_status_pending(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SESSION_PHANTOM_REVERTED event includes queue_status='pending' for clean."""
    wt_clean = tmp_path / "wt-qs-clean"
    sess_c = _mk_session("phantom-qs-c", "dead-qs-c")
    sess_c.name = "client-a/auto-dev/TICK-QSC"
    sess_c.branch = None
    sess_c.worktree_path = wt_clean
    save_state(CwState(sessions=[sess_c]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="TICK-QSC",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                )
            ]
        )
    )
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    # Hermetic gh: the reconcile() pre-pass must not shell out to a real gh
    # binary (absent/misconfigured hosts would route the ticket to gh_blocked
    # and mask the phantom disposition under test).
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.probe_checked_out_branch",
        lambda _p: OnBranch("auto-dev/TICK-QSC"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: None,
    )
    monkeypatch.setattr("cw.reconcile.core.load_orchestrator_config", _auto_config)
    reconcile()

    events = read_events(
        consumer="test-qs-clean",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    assert events[0].payload["queue_status"] == "pending"


# ---------------------------------------------------------------------------
# dirty-worktree push-notification storm regression tests (GitHub #763)
# ---------------------------------------------------------------------------


def test_reap_reason_phantom_surface(
    tmp_config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_reconcile_locked phantom sweep sets reap_reason=phantom_surface."""
    sess = _mk_session("phantom-s1", "dead-ref")
    sess.name = "client-a/auto-dev/PHANTOM-1"
    save_state(CwState(sessions=[sess]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="PHANTOM-1",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="phantom-s1",
                )
            ]
        )
    )
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "decoy000"}],
    )
    monkeypatch.setattr("cw.reconcile.core.load_orchestrator_config", _auto_config)

    reconcile()

    reloaded = load_state()
    s = reloaded.find_by_name_or_id("phantom-s1")
    assert s is not None
    assert s.reap_reason == ReapReason.PHANTOM_SURFACE


def test_detect_phantom_candidates_crash_complete(
    tmp_config_dir: Path,
) -> None:
    """DAEMON session in phantom_set, no sentinel → CRASH_COMPLETE."""
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-crash-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        now=started_at,
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.ticket_id == "phantom-crash-1"
    assert _state_queue_snapshot() == snap


def test_detect_phantom_candidates_crashes_unreconstructable_terminal_result(
    tmp_config_dir: Path,
) -> None:
    """#536 as narrowed by #1762: an unreconstructable terminal result still crashes.

    ``{"status": "shipped"}`` satisfies ``_has_terminal_sentinel``'s bare
    key-presence check but validates against neither arm of the
    AutoDevResult/BlockedResult union, so there is nothing to route
    constructively. #536 originally ``continue``d past it, leaving the row
    RUNNING forever; it now falls through to the ordinary CRASH_COMPLETE
    pipeline, which ``reap_policy`` still governs. A sibling phantom with no
    emitted result crashes exactly as before.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    gated = _mk_phantom_daemon_session("phantom-emit-1", started_at)
    gated.last_result = {"status": "shipped"}
    ungated = _mk_phantom_daemon_session("phantom-emit-2", started_at)
    state = CwState(sessions=[gated, ungated])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={gated.id, ungated.id},
        now=started_at,
    )

    assert {c.session_id: c.proposed_action for c in candidates} == {
        gated.id: ProposedAction.CRASH_COMPLETE,
        ungated.id: ProposedAction.CRASH_COMPLETE,
    }
    # Purity: detection makes zero writes.
    assert _state_queue_snapshot() == snap


def test_detect_phantom_candidates_salvage_on_terminal_sentinel(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """DAEMON session in phantom_set with terminal sentinel → SALVAGE_COMPLETION."""
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    home = Path.home()
    worktree = tmp_path / "wt-phantom-salv"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    # surface_ref must match the prefix used by _write_salvage_transcript
    sess = _mk_phantom_daemon_session(
        "phantom-salv-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "phantom-salv-1"
    _write_salvage_transcript(home, worktree, "csid-salv", payload)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        now=started_at,
    )

    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.SALVAGE_COMPLETION
    assert _state_queue_snapshot() == snap


def test_detect_phantom_candidates_worker_crash_no_ticket(
    tmp_config_dir: Path,
) -> None:
    """Ticketless worker in phantom_set → CRASH_COMPLETE, ticket_id is None."""
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = Session(
        id="phantom-user-1",
        name="client-a/impl",  # no auto-dev/ prefix → no ticket_id
        client="client-a",
        purpose=SessionPurpose.IMPL,
        status=SessionStatus.ACTIVE,
        workspace_path=Path("/tmp/ws"),
        surface_ref="dead-ref",
        started_at=started_at,
    )
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        now=started_at,
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.ticket_id is None
    assert _state_queue_snapshot() == snap


def test_detect_phantom_candidates_worktree_dirty_on_candidate(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom with dirty worktree → candidate.worktree_dirty True; bytes unchanged."""

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    wt = tmp_path / "wt-dirty"
    wt.mkdir()
    sess = _mk_phantom_daemon_session("phantom-dirty-1", started_at, worktree_path=wt)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    monkeypatch.setattr(
        "cw.reconcile._shared.worktree_dirty_reason_by_path",
        lambda _c, _p: "2 uncommitted path(s)",
    )

    candidates = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        now=started_at,
    )

    assert len(candidates) == 1
    assert candidates[0].worktree_dirty is True
    assert candidates[0].worktree_dirty_reason == "2 uncommitted path(s)"
    assert _state_queue_snapshot() == snap


def test_detect_phantom_candidates_worktree_clean_reason_none_on_candidate(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Phantom with clean worktree → worktree_dirty False, reason None (#2118)."""

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    wt = tmp_path / "wt-clean"
    wt.mkdir()
    sess = _mk_phantom_daemon_session("phantom-clean-1", started_at, worktree_path=wt)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    monkeypatch.setattr(
        "cw.reconcile._shared.worktree_dirty_reason_by_path", lambda _c, _p: None
    )

    candidates = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        now=started_at,
    )

    assert len(candidates) == 1
    assert candidates[0].worktree_dirty is False
    assert candidates[0].worktree_dirty_reason is None
    assert _state_queue_snapshot() == snap


def test_detect_phantom_candidates_usage_limit_detected_true(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """DAEMON phantom with usage-limit transcript → usage_limit_detected=True (#804)."""
    from cw.reconcile import ProposedAction

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-ul-phantom"
    sess = _mk_phantom_daemon_session(
        "phantom-ul-1",
        started_at,
        surface_ref="ul-phantom-ref",
        worktree_path=worktree,
    )
    transcript = _write_idle_transcript_with_text(
        home,
        worktree,
        "You've hit your session limit · resets 5:00am",
        filename="ul-phantom-ref-sess-804.jsonl",
    )
    # Timestamp transcript after session start so _detect_usage_limit finds it.
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = detect_phantom_prefetched(
        state, phantom_set={sess.id}, now=started_at + timedelta(seconds=60)
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.usage_limit_detected is True


def test_detect_phantom_candidates_usage_limit_false_when_no_transcript(
    tmp_config_dir: Path,
) -> None:
    """DAEMON phantom with no transcript → usage_limit_detected=False (#804)."""
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-noul-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(
        state, phantom_set={sess.id}, now=started_at
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.usage_limit_detected is False


def test_detect_phantom_candidates_usage_limit_recent_at_tail_true(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#1345: a limit message at the transcript tail is recent → detected True."""
    from cw.reconcile import ProposedAction

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-ul-recent"
    sess = _mk_phantom_daemon_session(
        "phantom-ul-recent",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _ul_record("working on it", "2026-01-01T00:00:10+00:00"),
            _ul_record(
                "You've hit your session limit · resets 5am",
                "2026-01-01T00:00:20+00:00",
            ),
        ],
    )
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = detect_phantom_prefetched(
        state, phantom_set={sess.id}, now=started_at + timedelta(seconds=60)
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.usage_limit_detected is True


@pytest.mark.parametrize("timestamped", [True, False])
@pytest.mark.parametrize(
    ("age", "backoff", "expected"),
    [(300, 3600, True), (301, 3600, False), (59, 60, True), (60, 60, False)],
)
def test_phantom_limit_wall_clock_bound(
    tmp_config_dir: Path,
    tmp_path: Path,
    timestamped: bool,
    age: int,
    backoff: int,
    expected: bool,
) -> None:
    """#4431: bound the last match by wall time even with a zero tail gap."""
    observed = datetime(2026, 1, 1, tzinfo=UTC)
    now = observed + timedelta(seconds=age)
    worktree = tmp_path / "wt-limit"
    sess = _mk_phantom_daemon_session(
        "phantom-limit",
        observed - timedelta(minutes=1),
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    transcript = _write_transcript_records(
        Path.home(),
        worktree,
        [
            _ul_record(
                "Usage limit reached, so I'm stopping.",
                observed.isoformat() if timestamped else None,
            )
        ],
    )
    # An unrelated fresh write must not refresh a timestamped match.
    modified = (now if timestamped else observed).timestamp()
    os.utime(transcript, (modified, modified))
    candidates = detect_phantom_prefetched(
        CwState(sessions=[sess]),
        {sess.id},
        now=now,
        config=OrchestratorConfig(usage_limit_backoff_seconds=backoff),
    )
    assert candidates[0].usage_limit_detected is expected


@pytest.mark.parametrize("path_found", [False, True])
def test_undated_phantom_limit_loses_transcript_after_scan(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path_found: bool,
) -> None:
    """No backoff if the undated match loses its only clock before stat."""
    now = datetime(2026, 1, 1, tzinfo=UTC)
    worktree = tmp_path / "wt-vanished"
    sess = _mk_phantom_daemon_session(
        "phantom-vanished",
        now - timedelta(minutes=1),
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    transcript = _write_transcript_records(
        Path.home(), worktree, [_ul_record("Usage limit reached", None)]
    )
    os.utime(transcript, (now.timestamp(), now.timestamp()))
    state = CwState(sessions=[sess])
    assert detect_phantom_prefetched(state, {sess.id}, now=now)[0].usage_limit_detected
    monkeypatch.setattr(
        "cw.reconcile.phantom._detect._locate_session_transcript",
        lambda _session: tmp_path / "gone.jsonl" if path_found else None,
    )
    (candidate,) = detect_phantom_prefetched(state, {sess.id}, now=now)
    assert not candidate.usage_limit_detected


def test_phantom_limit_clear_acknowledges_only_prior_client_evidence(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#4431: an operator clear holds until fresh evidence arrives."""
    from cw.dispatch_state_marks import clear_usage_limited_until

    now = datetime(2026, 1, 1, tzinfo=UTC)
    worktree = tmp_path / "wt-clear"
    sess = _mk_phantom_daemon_session(
        "phantom-clear",
        now - timedelta(minutes=2),
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    state = CwState(sessions=[sess])
    records = [_ul_record("Usage limit reached", now.isoformat())]
    _write_transcript_records(Path.home(), worktree, records)
    tick = now + timedelta(seconds=30)
    clear_usage_limited_until("client-b", cleared_at=now)
    assert detect_phantom_prefetched(state, {sess.id}, now=tick)[0].usage_limit_detected
    clear_usage_limited_until(sess.client, cleared_at=now)
    assert not detect_phantom_prefetched(state, {sess.id}, now=tick)[
        0
    ].usage_limit_detected
    records.append(_ul_record("Usage limit reached", tick.isoformat()))
    _write_transcript_records(Path.home(), worktree, records)
    assert detect_phantom_prefetched(state, {sess.id}, now=tick)[0].usage_limit_detected


def test_detect_phantom_candidates_usage_limit_stale_false(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """#1345: an early limit message with later unrelated work is stale → False."""
    from cw.reconcile import ProposedAction

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-ul-stale"
    sess = _mk_phantom_daemon_session(
        "phantom-ul-stale",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    transcript = _write_transcript_records(
        home,
        worktree,
        [
            _ul_record(
                "You've hit your session limit · resets 5am",
                "2026-01-01T00:00:10+00:00",
            ),
            # 301s after the match — beyond the 300s backoff window.
            _ul_record("unrelated later progress", "2026-01-01T00:05:11+00:00"),
        ],
    )
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = detect_phantom_prefetched(
        state, phantom_set={sess.id}, now=started_at + timedelta(seconds=60)
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.usage_limit_detected is False


def test_detect_phantom_candidates_provider_overload_detected_true(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """DAEMON phantom with a provider-overload transcript → True (#1923)."""
    from cw.reconcile import ProposedAction

    home = Path.home()

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    worktree = tmp_path / "wt-529-phantom"
    sess = _mk_phantom_daemon_session(
        "phantom-529-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    transcript = _write_transcript_records(
        home,
        worktree,
        [_notification_record(PROVIDER_OVERLOAD_TEXT, kind="queue-operation")],
    )
    after_ts = started_at.timestamp() + 60
    os.utime(str(transcript), (after_ts, after_ts))

    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = detect_phantom_prefetched(state, phantom_set={sess.id}, now=started_at)

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.provider_overload_detected is True


def test_detect_phantom_candidates_provider_overload_false_when_no_transcript(
    tmp_config_dir: Path,
) -> None:
    """DAEMON phantom with no transcript → provider_overload_detected=False (#1923)."""
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-529-notrans", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(
        state, phantom_set={sess.id}, now=started_at
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.provider_overload_detected is False


def test_detect_phantom_candidates_provider_overload_false_for_user_origin(
    tmp_config_dir: Path,
) -> None:
    """No overload signal without a transcript (#1923)."""
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_session("phantom-529-user", "gone-ref-user")
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(
        state, phantom_set={sess.id}, now=started_at
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.CRASH_COMPLETE
    assert c.provider_overload_detected is False


def test_phantom_sentinel_mismatch_veto_when_transcript_live(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """GitHub #1281: an already_refused phantom whose transcript is still
    actively advancing is vetoed instead of falling straight through to
    CRASH_COMPLETE -- the #1281 incident killed a session 56 seconds before
    its valid AUTO_DEV_RESULT landed.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    home = Path.home()
    worktree = tmp_path / "wt-sentinel-veto-live"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)

    sess = _mk_phantom_daemon_session(
        "phantom-veto-live-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    payload = _stage_complete_payload()
    payload["ticket_id"] = "phantom-veto-live-1"
    transcript = _write_salvage_transcript(
        home, worktree, "csid-phantom-veto-live", payload
    )
    # 30 seconds stale -- well under TRANSCRIPT_LIVENESS_WINDOW_SECONDS (300s).
    fresh_ts = (now - timedelta(seconds=30)).timestamp()
    os.utime(str(transcript), (fresh_ts, fresh_ts))

    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(state, phantom_set={sess.id}, now=now)

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
    assert c.stale_minutes is not None
    assert c.stale_minutes < 5
    assert not any(
        cand.proposed_action == ProposedAction.CRASH_COMPLETE for cand in candidates
    )


def test_phantom_sentinel_mismatch_veto_fires_when_transcript_stale(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A transcript stale beyond TRANSCRIPT_LIVENESS_WINDOW_SECONDS still vetoes
    the crash while the veto counter is under the cap (GitHub #2405, ADR-0014):
    transcript age no longer decides the fall-through; only the attempt cap
    does. Staleness is carried on the candidate as a diagnostic.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    home = Path.home()
    worktree = tmp_path / "wt-sentinel-veto-stale"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session(
        "phantom-veto-stale-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    payload = _stage_complete_payload()
    payload["ticket_id"] = "phantom-veto-stale-1"
    transcript = _write_salvage_transcript(
        home, worktree, "csid-phantom-veto-stale", payload
    )
    stale_ts = (started_at + timedelta(minutes=1)).timestamp()
    os.utime(str(transcript), (stale_ts, stale_ts))
    now = started_at + timedelta(seconds=TRANSCRIPT_LIVENESS_WINDOW_SECONDS + 3600)

    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(state, phantom_set={sess.id}, now=now)

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
    assert c.new_veto_count == 1
    assert c.stale_minutes == pytest.approx(
        (now - started_at - timedelta(minutes=1)).total_seconds() / 60.0
    )


def test_phantom_sentinel_mismatch_veto_fires_when_no_transcript(
    tmp_config_dir: Path,
) -> None:
    """An already_refused phantom with no locatable transcript is vetoed while
    the counter is under the cap (GitHub #2405): unlocatability is no longer a
    fail-toward-crash shortcut past the attempt cap. ``stale_minutes`` is None
    since there is no staleness to report.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-veto-notranscript-1", started_at)
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(
        state, phantom_set={sess.id}, now=started_at
    )

    assert len(candidates) == 1
    c = candidates[0]
    assert c.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
    assert c.new_veto_count == 1
    assert c.stale_minutes is None


def test_phantom_sentinel_mismatch_veto_disabled_keeps_age_fallback(
    tmp_config_dir: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A client outside #2405 rollout keeps the old fallback with shadow telemetry."""
    from cw.reconcile import ProposedAction

    home = Path.home()
    worktree = tmp_path / "wt-sentinel-veto-disabled"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(hours=2)
    sess = _mk_phantom_daemon_session(
        "phantom-veto-disabled-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    transcript = _write_salvage_transcript(
        home, worktree, "csid-phantom-veto-disabled", _stage_complete_payload()
    )
    stale_ts = (started_at + timedelta(minutes=1)).timestamp()
    os.utime(str(transcript), (stale_ts, stale_ts))
    clients_file = tmp_config_dir / ".config" / "cw" / "clients.yaml"
    clients_file.write_text(
        "clients:\n"
        "  client-a:\n"
        "    workspace_path: /tmp/ws-staged\n"
        "    sentinel_mismatch_veto_enabled: false\n"
    )
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    with caplog.at_level(logging.WARNING, logger="cw.reconcile.phantom._detect"):
        candidates = detect_phantom_prefetched(state, phantom_set={sess.id}, now=now)

    assert candidates[0].proposed_action == ProposedAction.CRASH_COMPLETE
    assert any(
        "sentinel.stage_mismatch_veto_shadowed" in record.message
        for record in caplog.records
    )


@pytest.mark.parametrize(
    "transcript_age_seconds",
    [pytest.param(30, id="fresh"), pytest.param(None, id="unlocatable")],
)
@pytest.mark.parametrize("dirty", [False, True], ids=["clean", "dirty"])
def test_phantom_sentinel_mismatch_veto_end_to_end_ignores_transcript_age(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transcript_age_seconds: int | None,
    dirty: bool,
) -> None:
    """GitHub #2405: detect + act with the counter under the cap vetoes for any
    transcript state -- including the unlocatable case that previously fell
    straight through to CRASH_COMPLETE -- and a dirty worktree is not parked
    BLOCKED_ON_USER while the veto holds. ``stale_minutes`` on the emitted
    ``session.sentinel_stage_mismatch_vetoed`` is a diagnostic: populated when
    the transcript is locatable, None otherwise.
    """
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.fire_push_notification", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "cw.reconcile._shared.worktree_dirty_reason_by_path",
        lambda _c, _p: "2 uncommitted path(s)" if dirty else None,
    )
    from cw.reconcile import _act_on_phantom_candidates, _detect_phantom_candidates

    home = Path.home()
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sid = "veto-e2e-age-1"
    worktree: Path | None = None
    if transcript_age_seconds is not None:
        worktree = tmp_path / "wt-veto-e2e-age"
        _write_fresh_refused_transcript(
            home,
            worktree,
            "csid-veto-e2e-age",
            now,
            stale_seconds=transcript_age_seconds,
        )
    sess = _mk_phantom_daemon_session(
        sid, started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=sid,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=sid,
                )
            ]
        )
    )
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    cands = _detect_phantom_candidates(
        state, phantom_set={sess.id}, now=now, config=config
    )
    call_and_drain(_act_on_phantom_candidates, state, cands, now=now, config=config)

    t = next(t for t in load_dev_queue().tasks if t.ticket_id == sid)
    assert t.status == QueueItemStatus.RUNNING
    s = next(s for s in load_state().sessions if s.id == sid)
    assert s.consecutive_sentinel_mismatch_vetoes == 1
    vetoed = read_events(
        consumer="test-veto-e2e-age",
        event_types=[OrchestratorEventType.SESSION_SENTINEL_STAGE_MISMATCH_VETOED],
    )
    assert len(vetoed) == 1
    if transcript_age_seconds is None:
        assert vetoed[0].payload["stale_minutes"] is None
    else:
        assert vetoed[0].payload["stale_minutes"] == pytest.approx(
            transcript_age_seconds / 60.0
        )


@pytest.mark.parametrize(
    "transcript_age_seconds",
    [
        pytest.param(30, id="fresh"),
        pytest.param(3600, id="stale"),
        pytest.param(None, id="unlocatable"),
    ],
)
def test_phantom_dirty_worktree_past_veto_cap_blocks_on_user_regardless_of_age(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transcript_age_seconds: int | None,
) -> None:
    """GitHub #2405: past the veto cap, a dirty already_refused phantom falls
    through to BLOCKED_ON_USER for every transcript state -- the dirty/clean
    routing downstream is decided by worktree evidence alone, and transcript age
    no longer gates whether that routing is reached.
    """
    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.fire_push_notification", lambda *_a, **_kw: None
    )
    monkeypatch.setattr(
        "cw.reconcile._shared.worktree_dirty_reason_by_path",
        lambda _c, _p: "2 uncommitted path(s)",
    )
    from cw.reconcile import _act_on_phantom_candidates

    home = Path.home()
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(hours=2)
    sid = "veto-dirty-cap-1"
    worktree = tmp_path / "wt-veto-dirty-cap"
    worktree.mkdir()
    if transcript_age_seconds is not None:
        _write_fresh_refused_transcript(
            home,
            worktree,
            "csid-veto-dirty-cap",
            now,
            stale_seconds=transcript_age_seconds,
        )
    sess = _mk_phantom_daemon_session(
        sid, started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    sess.consecutive_sentinel_mismatch_vetoes = 3  # past cap=2 (already escalated)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=sid,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=sid,
                )
            ]
        )
    )
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    cands = detect_phantom_prefetched(
        state, phantom_set={sess.id}, now=now, config=config
    )
    call_and_drain(_act_on_phantom_candidates, state, cands, now=now, config=config)

    t = next(t for t in load_dev_queue().tasks if t.ticket_id == sid)
    assert t.status == QueueItemStatus.BLOCKED_ON_USER
    assert (
        read_events(
            consumer="test-veto-dirty-cap",
            event_types=[OrchestratorEventType.SESSION_SENTINEL_STAGE_MISMATCH_VETOED],
        )
        == []
    )


def test_phantom_route_emitted_sentinel_refusal_stops_refiring(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """GitHub #1149: a phantom-path stage-mismatch refusal stamps the
    paused_status-only marker so the doomed ROUTE_EMITTED_SENTINEL candidate
    is not re-proposed on a subsequent detect pass -- it falls through to the
    ordinary CRASH_COMPLETE construction instead.
    """
    from cw.reconcile import ProposedAction
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    home = Path.home()
    worktree = tmp_path / "wt-phantom-refusal"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session(
        "phantom-refusal-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    payload = _stage_complete_payload()  # stage_reached="stage2_impl" (IMPL)
    payload["ticket_id"] = "phantom-refusal-1"
    _write_salvage_transcript(home, worktree, "csid-phantom-refusal", payload)
    state = CwState(sessions=[sess])
    save_state(state)
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    task = TicketTask(
        ticket_id="phantom-refusal-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-refusal-1",
        # Row already advanced past IMPL by the time this stale IMPL-leg
        # sentinel is discovered -- the #986 shape.
        stage=Stage.REVIEW,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidates = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        task_by_ticket={"phantom-refusal-1": task},
        now=started_at,
    )
    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.ROUTE_EMITTED_SENTINEL

    session_by_id = {s.id: s for s in state.sessions}
    accepted = _apply_phantom_routed_mutations(
        session_by_id, candidates, now=started_at
    )

    assert accepted == []
    reloaded = session_by_id["phantom-refusal-1"]
    assert reloaded.status != SessionStatus.COMPLETED
    assert reloaded.last_result == {
        "paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON
    }
    task_after = next(
        t for t in load_dev_queue().tasks if t.ticket_id == "phantom-refusal-1"
    )
    assert task_after.stage == Stage.REVIEW
    assert task_after.status == QueueItemStatus.RUNNING

    # #1281/#2405: the already_refused fall-through is vetoed until the
    # attempt cap is spent -- stamp the counter past the default cap so this
    # second pass exercises the CRASH_COMPLETE fall-through, not the veto.
    reloaded.consecutive_sentinel_mismatch_vetoes = (
        OrchestratorConfig().sentinel_mismatch_veto_cap + 1
    )
    now_2 = started_at + timedelta(hours=1)

    # Second detect pass over the now-marked session: the already_refused
    # skip check stops offering the same doomed advance candidate -- it
    # falls through to CRASH_COMPLETE instead.
    candidates_2 = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        task_by_ticket={"phantom-refusal-1": task_after},
        now=now_2,
    )
    assert len(candidates_2) == 1
    assert candidates_2[0].proposed_action == ProposedAction.CRASH_COMPLETE


def test_phantom_route_emitted_sentinel_refusal_marker_is_not_terminal_sentinel(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """Mirrors the idle-path equivalent: the phantom-path refusal marker
    carries no "status" key, so _has_terminal_sentinel stays False."""
    from cw.reconcile import _detect_phantom_candidates
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    home = Path.home()
    worktree = tmp_path / "wt-phantom-not-terminal"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session(
        "phantom-nt-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    payload = _stage_complete_payload()
    payload["ticket_id"] = "phantom-nt-1"
    _write_salvage_transcript(home, worktree, "csid-phantom-nt", payload)
    state = CwState(sessions=[sess])
    save_state(state)
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    task = TicketTask(
        ticket_id="phantom-nt-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-nt-1",
        stage=Stage.REVIEW,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        task_by_ticket={"phantom-nt-1": task},
        now=started_at,
    )
    session_by_id = {s.id: s for s in state.sessions}
    _apply_phantom_routed_mutations(session_by_id, candidates, now=started_at)

    reloaded = session_by_id["phantom-nt-1"]
    assert reloaded.last_result == {
        "paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON
    }
    assert _has_terminal_sentinel(reloaded) is False


def test_phantom_routed_mutations_completes_on_task_already_terminal(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """GitHub #2140: when the dev-queue task was already raced to a genuinely
    terminal status (COMPLETED/FAILED/CANCELLED) by a concurrent caller before
    this tick's lookup ran, ``_apply_sentinel_to_task`` reports
    ``routed=False, task_already_terminal=True`` -- the phantom session must
    be completed through the RFC 0012 door (``emit_result_on``) instead of
    stamping the merge-aware refusal marker over an already-resolved race
    (which would leave a default-config ``SIGNAL_ONLY`` orphan forever, per
    the ticket's investigation finding)."""
    from cw.models import LastResultSource
    from cw.reconcile import ProposedAction, _detect_phantom_candidates
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    home = Path.home()
    worktree = tmp_path / "wt-2140-phantom-terminal"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session(
        "2140-phantom-terminal",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    payload = _stage_complete_payload()
    payload["ticket_id"] = "2140-phantom-terminal"
    _write_salvage_transcript(home, worktree, "csid-2140-phantom-terminal", payload)
    state = CwState(sessions=[sess])
    save_state(state)
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    task = TicketTask(
        ticket_id="2140-phantom-terminal",
        client="client-a",
        status=QueueItemStatus.COMPLETED,
        session_id="2140-phantom-terminal",
        stage=Stage.FINALIZE,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    # Detect runs while last_result is still None -- the terminal race is
    # invisible to detect, only to apply (the ticket's investigation finding).
    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        task_by_ticket={"2140-phantom-terminal": task},
        now=started_at,
    )
    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.ROUTE_EMITTED_SENTINEL

    session_by_id = {s.id: s for s in state.sessions}
    accepted = _apply_phantom_routed_mutations(
        session_by_id, candidates, now=started_at
    )

    assert accepted == candidates
    routed_sentinel = candidates[0].routed_sentinel
    assert routed_sentinel is not None
    session = session_by_id["2140-phantom-terminal"]
    assert session.status == SessionStatus.COMPLETED
    assert session.last_result == routed_sentinel.model_dump(mode="json")
    assert session.last_result_source == LastResultSource.SALVAGE_TRANSCRIPT
    assert session.reap_reason == ReapReason.PHANTOM_SURFACE

    task_after = next(
        t for t in load_dev_queue().tasks if t.ticket_id == "2140-phantom-terminal"
    )
    assert task_after.status == QueueItemStatus.COMPLETED


def test_phantom_routed_mutations_terminal_refusal_preserves_existing_result(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """GitHub #2140: a ``task_already_terminal`` race must still respect
    first-writer-wins -- if another authority already recorded a terminal
    ``last_result`` on this phantom session between detect and apply, the
    door refuses and the foreign value/source survive byte-identical. Proves
    the new arm actually routes through ``emit_result_on`` rather than
    falling through to the raw ``session.last_result = ...`` assignment
    (#2206, out of scope), which would clobber the foreign value."""
    from cw.models import LastResultSource
    from cw.reconcile import _detect_phantom_candidates
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    home = Path.home()
    worktree = tmp_path / "wt-2140-phantom-terminal-refused"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session(
        "2140-phantom-terminal-refused",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    payload = _stage_complete_payload()
    payload["ticket_id"] = "2140-phantom-terminal-refused"
    _write_salvage_transcript(
        home, worktree, "csid-2140-phantom-terminal-refused", payload
    )
    state = CwState(sessions=[sess])
    save_state(state)
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    task = TicketTask(
        ticket_id="2140-phantom-terminal-refused",
        client="client-a",
        status=QueueItemStatus.COMPLETED,
        session_id="2140-phantom-terminal-refused",
        stage=Stage.FINALIZE,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    # Detect runs while last_result is still None (same rationale as the
    # acceptance test above); the foreign value lands afterward, simulating a
    # concurrent authority racing between this tick's detect and apply phases.
    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        task_by_ticket={"2140-phantom-terminal-refused": task},
        now=started_at,
    )
    assert len(candidates) == 1

    foreign = {"status": "shipped", "foreign_authority": True}
    sess.last_result = foreign
    sess.last_result_source = LastResultSource.STOP_HOOK_HARVEST

    session_by_id = {s.id: s for s in state.sessions}
    accepted = _apply_phantom_routed_mutations(
        session_by_id, candidates, now=started_at
    )

    assert accepted == []
    session = session_by_id["2140-phantom-terminal-refused"]
    assert session.status != SessionStatus.COMPLETED
    assert session.last_result == foreign
    assert session.last_result_source == LastResultSource.STOP_HOOK_HARVEST


def test_phantom_route_emitted_sentinel_refusal_preserves_existing_park_marker(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A stage-mismatch refusal must not clobber a pre-existing paused_status
    marker from another sweep, AND must still latch the refusal so the doomed
    candidate isn't re-offered forever (GitHub #1149 review findings).

    Unlike idle.py (whose detect phase only builds a ROUTE_EMITTED_SENTINEL
    candidate when session.last_result is already None), phantom.py's detect
    phase has no such precondition -- a session already legitimately parked by
    idle.py's watchdog (_SILENTLY_IDLE_REASON) can reach the refusal branch
    with last_result already set. Overwriting it wholesale would destroy that
    marker and defeat stalled.py's SKIP_PARKED check (which reads
    last_result.get("paused_status") for exactly that reason), silently
    un-parking a session another sweep correctly parked -- but *skipping* the
    stamp entirely in that case would re-open the refusal-loop this stamp
    exists to close (the doomed candidate would be re-offered every tick
    forever, since already_refused could never become True). The fix merges a
    second, independent flag (_SENTINEL_ADVANCE_REFUSED_KEY) into the existing
    dict instead of choosing between the two.
    """
    from cw.reconcile import ProposedAction
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    home = Path.home()
    worktree = tmp_path / "wt-phantom-preserve-marker"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session(
        "phantom-preserve-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    # Already parked by idle.py's watchdog on a prior tick.
    sess.last_result = {"paused_status": _SILENTLY_IDLE_REASON}
    payload = _stage_complete_payload()  # stage_reached="stage2_impl" (IMPL)
    payload["ticket_id"] = "phantom-preserve-1"
    _write_salvage_transcript(home, worktree, "csid-phantom-preserve", payload)
    state = CwState(sessions=[sess])
    save_state(state)
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    task = TicketTask(
        ticket_id="phantom-preserve-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-preserve-1",
        # Row already advanced past IMPL by the time this stale IMPL-leg
        # sentinel is discovered -- the #986 shape -- so this refuses.
        stage=Stage.REVIEW,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidates = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        task_by_ticket={"phantom-preserve-1": task},
        now=started_at,
    )
    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.ROUTE_EMITTED_SENTINEL

    session_by_id = {s.id: s for s in state.sessions}
    accepted = _apply_phantom_routed_mutations(
        session_by_id, candidates, now=started_at
    )

    assert accepted == []
    # #2513: the exited worker's refusal pages once, dead wording.
    assert (
        len(
            _attention_events(
                "test-phantom-2513-preserve",
                "phantom-preserve-1",
                paused_status=SENTINEL_STAGE_MISMATCH_DEAD_SESSION_REASON,
            )
        )
        == 1
    )
    reloaded = session_by_id["phantom-preserve-1"]
    # The pre-existing idle-watchdog park marker must survive the refusal --
    # not be overwritten -- with the refusal flag merged in alongside it.
    assert reloaded.last_result == {
        "paused_status": _SILENTLY_IDLE_REASON,
        "sentinel_advance_refused": True,
    }
    assert _has_terminal_sentinel(reloaded) is False

    # #1281/#2405: stamp the veto counter past the default cap so this second
    # pass exercises the CRASH_COMPLETE fall-through, not the veto.
    reloaded.consecutive_sentinel_mismatch_vetoes = (
        OrchestratorConfig().sentinel_mismatch_veto_cap + 1
    )
    now_2 = started_at + timedelta(hours=1)

    # Second detect pass over the now-marked session: already_refused must
    # still stop offering the same doomed advance candidate even though the
    # marker's paused_status value is idle.py's, not the #1149 refusal
    # reason -- it falls through to CRASH_COMPLETE instead.
    candidates_2 = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        task_by_ticket={"phantom-preserve-1": task},
        now=now_2,
    )
    assert len(candidates_2) == 1
    assert candidates_2[0].proposed_action == ProposedAction.CRASH_COMPLETE


def test_phantom_later_stage_sentinel_routes_forward_instead_of_looping(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """GitHub #1149 R1: a later-stage sentinel (a legitimate self-escalation
    the row hasn't caught up to) routes forward via the shared staged-advance
    authority -- it does NOT hit the #1149 R4 refusal branch, so no marker is
    stamped and the session completes normally.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    home = Path.home()
    worktree = tmp_path / "wt-phantom-later"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session(
        "phantom-later-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    payload = _stage_complete_payload()  # stage_reached="stage2_impl" (IMPL)
    payload["ticket_id"] = "phantom-later-1"
    _write_salvage_transcript(home, worktree, "csid-phantom-later", payload)
    state = CwState(sessions=[sess])
    save_state(state)
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    task = TicketTask(
        ticket_id="phantom-later-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-later-1",
        # PLAN is EARLIER than the sentinel's mapped IMPL stage -> "later"
        # position: a legitimate self-escalation, walked forward.
        stage=Stage.PLAN,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        task_by_ticket={"phantom-later-1": task},
        now=started_at,
    )
    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.ROUTE_EMITTED_SENTINEL

    session_by_id = {s.id: s for s in state.sessions}
    accepted = _apply_phantom_routed_mutations(
        session_by_id, candidates, now=started_at
    )

    assert len(accepted) == 1
    reloaded = session_by_id["phantom-later-1"]
    assert reloaded.status == SessionStatus.COMPLETED
    assert reloaded.completed_reason == CompletionReason.NORMAL
    assert reloaded.last_result is not None
    assert reloaded.last_result.get("paused_status") is None

    # Walk PLAN -> IMPL (matching sentinel's stage), then Rule 3's
    # stage_complete advance moves IMPL -> REVIEW; session_id cleared by the
    # landing Rule's own genuine advance.
    task_after = next(
        t for t in load_dev_queue().tasks if t.ticket_id == "phantom-later-1"
    )
    assert task_after.stage == Stage.REVIEW
    assert task_after.status == QueueItemStatus.PENDING
    assert task_after.session_id is None


def test_act_on_phantom_candidates_propagates_usage_limited(
    tmp_config_dir: Path,
) -> None:
    """_act_on_phantom_candidates returns usage_limited=True when a CRASH_COMPLETE
    candidate carries usage_limit_detected=True (#804)."""
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-ul-act-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-ul-act-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-ul-act-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="phantom-ul-act-1",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="phantom-ul-act-1",
        worktree_dirty=False,
        usage_limit_detected=True,
        client="client-a",
        worktree_path=None,
    )

    _, usage_limited, _, _, _ = call_and_drain(
        _act_on_phantom_candidates, state, [candidate], now=now, config=_auto_config()
    )

    assert usage_limited is True


def test_act_on_phantom_candidates_usage_limited_false_without_flag(
    tmp_config_dir: Path,
) -> None:
    """_act_on_phantom_candidates returns usage_limited=False when no candidate
    has usage_limit_detected=True (#804)."""
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-noul-act-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-noul-act-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-noul-act-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="phantom-noul-act-1",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="phantom-noul-act-1",
        worktree_dirty=False,
        usage_limit_detected=False,
        client="client-a",
        worktree_path=None,
    )

    _, usage_limited, _, _, _ = call_and_drain(
        _act_on_phantom_candidates, state, [candidate], now=now, config=_auto_config()
    )

    assert usage_limited is False


def test_act_on_phantom_candidates_signal_only_still_propagates_usage_limited(
    tmp_config_dir: Path,
) -> None:
    """Under signal_only (default) policy, a CRASH_COMPLETE candidate with
    usage_limit_detected=True is routed to BLOCKED_ON_USER (filtered from
    auto-reap), but usage_limited=True is still returned in position 2 (#804).

    This exercises the early-return path at line 538 of phantom.py that
    returns `usage_limited` instead of hard-coded `False`."""
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-ul-so-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-ul-so-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-ul-so-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="phantom-ul-so-1",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="phantom-ul-so-1",
        worktree_dirty=False,
        usage_limit_detected=True,
        client="client-a",
        worktree_path=None,
    )

    # OrchestratorConfig() has reap_policy=SIGNAL_ONLY (the default), which
    # routes clean CRASH_COMPLETE candidates to BLOCKED_ON_USER and removes
    # them from the auto-reap list — triggering the early-return on line 538.
    _, usage_limited, _, _, _ = call_and_drain(
        _act_on_phantom_candidates,
        state,
        [candidate],
        now=now,
        config=OrchestratorConfig(),
    )

    assert usage_limited is True


# --- Act dispatcher tests ---


def test_act_on_phantom_crash_routes_pending(
    tmp_config_dir: Path,
) -> None:
    """CRASH_COMPLETE (dirty=False) → queue PENDING + SESSION_PHANTOM_REVERTED."""
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-act-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-act-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-act-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="phantom-act-1",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="phantom-act-1",
        worktree_dirty=False,
        client="client-a",
        worktree_path=None,
    )

    result = call_and_drain(
        _act_on_phantom_candidates, state, [candidate], now=now, config=_auto_config()
    )
    _, _, _, _, _ = result

    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "phantom-act-1")
    assert t.status == QueueItemStatus.PENDING

    events = read_events(
        consumer="test-phantom-act-1",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    assert events[0].payload["worktree_dirty"] is False


def test_phantom_revert_skips_row_carrying_fix_dispatch_hold(
    tmp_config_dir: Path,
) -> None:
    """A row holding an unconsumed fix-loop handoff is never phantom-reverted (#2204).

    Direct single-row analog of ``test_act_on_phantom_crash_routes_pending``:
    same CRASH_COMPLETE candidate naming the row's own ticket id, but the row
    carries ``pending_fix_dispatch`` and must be left alone -- it belongs to
    ``cw.reconcile.fix_dispatch`` for the whole handoff, and reverting it here
    would strand the handoff on a PENDING row for ``_build_dispatch_jobs`` to
    classify as stale and drop.
    """
    from cw.reconcile._shared import ProposedAction, ReapCandidate
    from cw.reconcile.phantom import _apply_phantom_queue_mutations

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("fdh-phantom-1", started_at)
    pending: PendingFixDispatch = _make_pending_fix_dispatch()
    task = TicketTask(
        ticket_id="fdh-phantom-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="fdh-phantom-1",
        pending_fix_dispatch=pending,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="fdh-phantom-1",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="fdh-phantom-1",
        client="client-a",
    )
    ticket_ids_to_revert: list[str] = []

    _apply_phantom_queue_mutations(
        {sess.id: sess}, [candidate], [], [], [], {}, set(), ticket_ids_to_revert, []
    )

    t = next(t for t in load_dev_queue().tasks if t.ticket_id == "fdh-phantom-1")
    assert t.status == QueueItemStatus.RUNNING
    assert t.session_id == "fdh-phantom-1"
    assert t.pending_fix_dispatch is not None
    assert ticket_ids_to_revert == []


def test_act_on_phantom_dirty_routes_blocked(
    tmp_config_dir: Path,
) -> None:
    """CRASH_COMPLETE (dirty=True) → BLOCKED_ON_USER + SESSION_PHANTOM_REVERTED."""
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-act-dirty-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-act-dirty-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-act-dirty-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="phantom-act-dirty-1",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="phantom-act-dirty-1",
        worktree_dirty=True,
        worktree_dirty_reason="2 uncommitted path(s)",
        client="client-a",
        worktree_path=None,
    )

    call_and_drain(_act_on_phantom_candidates, state, [candidate], now=now)

    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "phantom-act-dirty-1")
    assert t.status == QueueItemStatus.BLOCKED_ON_USER

    events = read_events(
        consumer="test-phantom-dirty-1",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    assert events[0].payload["worktree_dirty"] is True
    assert events[0].payload["worktree_dirty_reason"] == "2 uncommitted path(s)"


def test_act_on_phantom_crash_payload_carries_provider_overload_detected_clean(
    tmp_config_dir: Path,
) -> None:
    """A clean CRASH_COMPLETE candidate's payload carries provider_overload_detected

    (#1923). Mirrors test_act_on_phantom_crash_routes_pending, plus the new field.
    """
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-529-payload-clean", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-529-payload-clean",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-529-payload-clean",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="phantom-529-payload-clean",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="phantom-529-payload-clean",
        worktree_dirty=False,
        provider_overload_detected=True,
        client="client-a",
        worktree_path=None,
    )

    call_and_drain(
        _act_on_phantom_candidates, state, [candidate], now=now, config=_auto_config()
    )

    events = read_events(
        consumer="test-phantom-529-payload-clean",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    assert events[0].payload["provider_overload_detected"] is True


def test_act_on_phantom_crash_payload_carries_provider_overload_detected_dirty(
    tmp_config_dir: Path,
) -> None:
    """A dirty CRASH_COMPLETE candidate's payload also carries

    provider_overload_detected (#1923) -- both branches of
    _emit_phantom_terminal_events share one payload dict.
    """
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-529-payload-dirty", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-529-payload-dirty",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-529-payload-dirty",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="phantom-529-payload-dirty",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="phantom-529-payload-dirty",
        worktree_dirty=True,
        worktree_dirty_reason="2 uncommitted path(s)",
        provider_overload_detected=True,
        client="client-a",
        worktree_path=None,
    )

    call_and_drain(_act_on_phantom_candidates, state, [candidate], now=now)

    events = read_events(
        consumer="test-phantom-529-payload-dirty",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert len(events) == 1
    assert events[0].payload["provider_overload_detected"] is True
    assert events[0].payload["worktree_dirty_reason"] == "2 uncommitted path(s)"


def test_provider_overload_detected_does_not_bypass_signal_only_routing(
    tmp_config_dir: Path,
) -> None:
    """A1/R1 regression (#1923): provider_overload_detected=True on a clean

    CRASH_COMPLETE candidate under reap_policy: signal_only still routes
    through the ordinary signal_mutations/BLOCKED_ON_USER path exactly like
    any other signal_only candidate -- it does NOT get
    unresolved_subagent_spawn's unconditional-override treatment, and
    _route_phantom_by_policy's auto_candidates/signal_mutations split is
    unaffected by the new field's value. Modeled on the sibling
    signal-only routing test (usage_limit_detected) two definitions above.
    """
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_session("po-so-phantom-1", "gone-ref")
    sess.name = "client-a/auto-dev/po-so-phantom-1"
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="po-so-phantom-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="po-so-phantom-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="po-so-phantom-1",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="po-so-phantom-1",
        worktree_dirty=False,
        provider_overload_detected=True,
        client="client-a",
    )

    reverted, _usage, _salvaged, _results, _ = call_and_drain(
        _act_on_phantom_candidates,
        state,
        [candidate],
        now=now,
        config=OrchestratorConfig(),
    )

    # Not in the auto-reverted-to-PENDING return list; routed to BLOCKED_ON_USER
    # under the ordinary signal_only disposition, same as any other candidate.
    assert "po-so-phantom-1" not in reverted
    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "po-so-phantom-1")
    assert t.status == QueueItemStatus.BLOCKED_ON_USER
    assert t.disposition == ReapReason.PHANTOM_SURFACE.value


# ---------------------------------------------------------------------------
# Additional act-phase tests addressing coverage gaps (GitHub #552 fix cycle 1)
# ---------------------------------------------------------------------------


def test_act_on_phantom_salvage_completion_routes_queue_and_emits_event(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SALVAGE_COMPLETION phantom → session COMPLETED, queue COMPLETED, event."""
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client",
        FakeNativeDaemonClient,
    )

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session("phantom-salv-act-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-salv-act-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-salv-act-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "phantom-salv-act-1"
    result = AutoDevResult.model_validate(payload)
    candidate = ReapCandidate(
        session_id="phantom-salv-act-1",
        proposed_action=ProposedAction.SALVAGE_COMPLETION,
        ticket_id="phantom-salv-act-1",
        salvage_result=result,
        salvage_csid="csid-phantom-salv",
        client="client-a",
        worktree_path=None,
    )

    _, _, salvaged_ids, _, _ = call_and_drain(
        _act_on_phantom_candidates, state, [candidate], now=now
    )

    assert sess.status == SessionStatus.COMPLETED
    assert "phantom-salv-act-1" in salvaged_ids

    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "phantom-salv-act-1")
    assert t.status == QueueItemStatus.COMPLETED

    events = read_events(
        consumer="test-phantom-salv-act-1",
        event_types=[OrchestratorEventType.SESSION_COMPLETED],
    )
    assert len(events) == 1
    assert events[0].payload["salvaged"] is True
    assert events[0].payload["crashed"] is False


def test_phantom_salvage_stores_posted_ids_on_every_row(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client",
        FakeNativeDaemonClient,
    )
    tid = "phantom-salv-claim"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    state = CwState(sessions=[_mk_phantom_daemon_session(tid, started_at)])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=tid,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=tid,
                ),
                TicketTask(
                    ticket_id=tid,
                    client="client-a",
                    status=QueueItemStatus.CANCELLED,
                ),
            ]
        )
    )
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = tid
    payload["posted_comment_ids"] = ["IC_claim"]
    candidate = ReapCandidate(
        session_id=tid,
        proposed_action=ProposedAction.SALVAGE_COMPLETION,
        ticket_id=tid,
        salvage_result=AutoDevResult.model_validate(payload),
        salvage_csid="csid-phantom-claim",
        client="client-a",
        worktree_path=None,
    )

    call_and_drain(
        _act_on_phantom_candidates,
        state,
        [candidate],
        now=datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC),
    )

    assert [
        [(claim.comment_id, claim.session_id) for claim in task.posted_comments]
        for task in load_dev_queue().tasks
    ] == [[("IC_claim", tid)], [("IC_claim", tid)]]


def test_phantom_salvage_operator_unavailable_stamps_awaiting_operator(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RFC 0011 A1 (#1254): phantom.py's salvaged-ticket queue arm reads the
    salvaged result's blocker.reason, so an operator-unavailable merge_gate_blocked
    salvage stamps the hold-class disposition."""
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client",
        FakeNativeDaemonClient,
    )

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)

    sess = _mk_phantom_daemon_session("phantom-hold-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-hold-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-hold-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    payload = _make_terminal_payload("merge_gate_blocked", "phantom-hold-1")
    payload["blocker"] = {
        "stage": "stage4a_merge_gate",
        "reason": "operator_unavailable",
    }
    result = AutoDevResult.model_validate(payload)
    candidate = ReapCandidate(
        session_id="phantom-hold-1",
        proposed_action=ProposedAction.SALVAGE_COMPLETION,
        ticket_id="phantom-hold-1",
        salvage_result=result,
        salvage_csid="csid-phantom-hold",
        client="client-a",
        worktree_path=None,
    )

    call_and_drain(_act_on_phantom_candidates, state, [candidate], now=now)

    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "phantom-hold-1")
    assert t.disposition == "awaiting_operator"


def test_act_on_phantom_sentinel_mismatch_veto_persists_consecutive_count(
    tmp_config_dir: Path,
) -> None:
    """SENTINEL_STAGE_MISMATCH_VETOED candidate persists its new_veto_count onto
    the session and emits the vetoed event.

    session.sentinel_stage_mismatch_vetoed fires; the task stays RUNNING and the
    session stays ACTIVE, but the veto count IS persisted so the veto is bounded
    across ticks (#1449, was zero-mutation under #1281).
    """
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-veto-act-1", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="phantom-veto-act-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="phantom-veto-act-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    # #1449 fix cycle 2: use a distinctive new_veto_count (not 1, the value the
    # session-mutation assertion below would also converge on for a fresh
    # session) so the payload assertion actually proves the field is copied
    # from candidate.new_veto_count, not a coincidentally-matching constant.
    candidate = ReapCandidate(
        session_id="phantom-veto-act-1",
        proposed_action=ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED,
        ticket_id="phantom-veto-act-1",
        client="client-a",
        stale_minutes=4.2,
        new_veto_count=7,
    )

    call_and_drain(_act_on_phantom_candidates, state, [candidate], now=now)

    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "phantom-veto-act-1")
    assert t.status == QueueItemStatus.RUNNING
    assert t.disposition is None

    reloaded = load_state()
    s = next(s for s in reloaded.sessions if s.id == "phantom-veto-act-1")
    assert s.status == SessionStatus.ACTIVE
    assert s.consecutive_sentinel_mismatch_vetoes == 7

    events = read_events(
        consumer="test-phantom-veto-act-1",
        event_types=[OrchestratorEventType.SESSION_SENTINEL_STAGE_MISMATCH_VETOED],
    )
    assert len(events) == 1
    payload = events[0].payload
    assert payload["ticket_id"] == "phantom-veto-act-1"
    assert payload["client"] == "client-a"
    assert payload["session_id"] == "phantom-veto-act-1"
    assert payload["stale_minutes"] == 4.2
    assert payload["new_veto_count"] == 7


def _write_fresh_refused_transcript(
    home: Path,
    worktree: Path,
    csid: str,
    now: datetime,
    *,
    stale_seconds: int = 30,
) -> None:
    """Write a stage_complete transcript for an already_refused phantom, stamped
    ``stale_seconds`` behind *now* so it reads LIVE (#1449 cap tests)."""
    payload = _stage_complete_payload()
    transcript = _write_salvage_transcript(home, worktree, csid, payload)
    fresh_ts = (now - timedelta(seconds=stale_seconds)).timestamp()
    os.utime(str(transcript), (fresh_ts, fresh_ts))


def test_sentinel_mismatch_veto_candidate_stamps_incrementing_veto_count(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A LIVE already_refused phantom below the cap yields a
    SENTINEL_STAGE_MISMATCH_VETOED candidate whose new_veto_count is the current
    count + 1, with exhausted False (#1449)."""
    from cw.reconcile import ProposedAction
    from cw.reconcile.phantom import _sentinel_mismatch_veto_candidate

    home = Path.home()
    worktree = tmp_path / "wt-veto-count"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "veto-count-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    _write_fresh_refused_transcript(home, worktree, "csid-veto-count", now)
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    sess.consecutive_sentinel_mismatch_vetoes = 0
    cand0, exhausted0, stale_seconds0 = _sentinel_mismatch_veto_candidate(
        sess, "veto-count-1", "default", now=now, config=config
    )
    assert cand0 is not None
    assert cand0.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
    assert cand0.new_veto_count == 1
    assert exhausted0 is False
    # _write_fresh_refused_transcript's default stale_seconds=30 makes this
    # deterministic -- assert the exact value, not just non-None (#1449 fix
    # cycle 3).
    assert stale_seconds0 == pytest.approx(30.0)

    sess.consecutive_sentinel_mismatch_vetoes = 1
    cand1, exhausted1, stale_seconds1 = _sentinel_mismatch_veto_candidate(
        sess, "veto-count-1", "default", now=now, config=config
    )
    assert cand1 is not None
    assert cand1.new_veto_count == 2
    assert exhausted1 is False
    assert stale_seconds1 == pytest.approx(30.0)


def test_sentinel_mismatch_veto_candidate_returns_none_once_cap_reached(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """An already_refused phantom already at the cap returns
    (None, True, stale_seconds) regardless of transcript state: the veto is
    exhausted and the caller falls through to CRASH_COMPLETE, carrying the
    staleness read on this tick as a diagnostic (#1449, #2405)."""
    from cw.reconcile.phantom import _sentinel_mismatch_veto_candidate

    home = Path.home()
    worktree = tmp_path / "wt-veto-capped"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "veto-capped-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    _write_fresh_refused_transcript(home, worktree, "csid-veto-capped", now)
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)
    sess.consecutive_sentinel_mismatch_vetoes = 2

    cand, exhausted, stale_seconds = _sentinel_mismatch_veto_candidate(
        sess, "veto-capped-1", "default", now=now, config=config
    )
    assert cand is None
    assert exhausted is True
    assert stale_seconds == pytest.approx(30.0)


def test_sentinel_mismatch_veto_candidate_already_escalated_no_stale_minutes(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """An already_refused phantom already PAST the cap (count > cap, not
    == cap -- i.e. already escalated on a prior tick) returns
    (None, False, None) regardless of transcript state: exhausted is False
    (edge-triggering: no re-escalation) AND stale_seconds is None (#1449 fix
    cycle 3 regression test; #2405 dropped the transcript-liveness gate).

    Guards against a fix-cycle-2 regression where this sub-case leaked a
    non-None stale_seconds, which would have let an already-escalated
    session's CRASH_COMPLETE candidate carry a populated stale_minutes despite
    veto_cap_exhausted=False -- violating the field's cap-exhaustion-only
    invariant (caught in review before merge, never shipped)."""
    from cw.reconcile.phantom import _sentinel_mismatch_veto_candidate

    home = Path.home()
    worktree = tmp_path / "wt-veto-already-escalated"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "veto-already-escalated-1",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    _write_fresh_refused_transcript(home, worktree, "csid-veto-already-escalated", now)
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)
    # cap + 1: the act phase's post-escalation stamp (see
    # test_sentinel_mismatch_veto_escalation_fires_once_not_every_tick), not the
    # cap itself.
    sess.consecutive_sentinel_mismatch_vetoes = 3

    cand, exhausted, stale_seconds = _sentinel_mismatch_veto_candidate(
        sess, "veto-already-escalated-1", "default", now=now, config=config
    )
    assert cand is None
    assert exhausted is False
    assert stale_seconds is None


def test_sentinel_mismatch_veto_candidate_cap_fires_on_stale_transcript_too(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A genuinely stale transcript with the counter at the cap reports the cap
    as exhausted (GitHub #2405): staleness no longer overrides the attempt-cap
    decision, so the escalation fires for stale and fresh transcripts alike,
    carrying the stale age as a diagnostic."""
    from cw.reconcile.phantom import _sentinel_mismatch_veto_candidate

    home = Path.home()
    worktree = tmp_path / "wt-veto-stale"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 2, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session(
        "veto-stale-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    # Stamp the transcript at now-1h (mtime strictly after started_at so it stays
    # locatable) — well past TRANSCRIPT_LIVENESS_WINDOW_SECONDS (300s), so stale.
    _write_fresh_refused_transcript(
        home, worktree, "csid-veto-stale", now, stale_seconds=3600
    )
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)
    sess.consecutive_sentinel_mismatch_vetoes = 2  # at cap, transcript stale

    cand, exhausted, stale_seconds = _sentinel_mismatch_veto_candidate(
        sess, "veto-stale-1", "default", now=now, config=config
    )
    assert cand is None
    assert exhausted is True
    assert stale_seconds == pytest.approx(3600.0)


@pytest.mark.parametrize(
    "transcript_age_seconds",
    [
        pytest.param(0, id="age_0"),
        pytest.param(30, id="fresh"),
        pytest.param(TRANSCRIPT_LIVENESS_WINDOW_SECONDS, id="at_window"),
        pytest.param(3600, id="stale"),
        pytest.param(None, id="unlocatable"),
    ],
)
@pytest.mark.parametrize(
    ("veto_count", "expect_veto", "expect_exhausted"),
    [
        pytest.param(0, True, False, id="count_0"),
        pytest.param(1, True, False, id="count_cap_minus_1"),
        pytest.param(2, False, True, id="count_at_cap"),
        pytest.param(3, False, False, id="count_past_cap"),
    ],
)
def test_sentinel_mismatch_veto_candidate_outcome_tracks_only_the_cap(
    tmp_config_dir: Path,
    tmp_path: Path,
    transcript_age_seconds: int | None,
    veto_count: int,
    expect_veto: bool,
    expect_exhausted: bool,
) -> None:
    """GitHub #2405 (ADR-0014): ``(veto is not None, cap_exhausted)`` depends on
    ``consecutive_sentinel_mismatch_vetoes`` vs. the cap alone, for every
    transcript age including an unlocatable transcript. ``stale_seconds`` is
    a diagnostic: the read age when locatable and the tick is under/at the cap,
    None when unlocatable or already past the cap."""
    from cw.reconcile.phantom import _sentinel_mismatch_veto_candidate

    home = Path.home()
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(hours=2)
    worktree: Path | None = None
    if transcript_age_seconds is not None:
        worktree = tmp_path / "wt-veto-sweep"
        _write_fresh_refused_transcript(
            home, worktree, "csid-veto-sweep", now, stale_seconds=transcript_age_seconds
        )
    sess = _mk_phantom_daemon_session(
        "veto-sweep-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.consecutive_sentinel_mismatch_vetoes = veto_count
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    cand, exhausted, stale_seconds = _sentinel_mismatch_veto_candidate(
        sess, "veto-sweep-1", "default", now=now, config=config
    )

    assert (cand is not None) is expect_veto
    assert exhausted is expect_exhausted
    reports_staleness = transcript_age_seconds is not None and (
        expect_veto or expect_exhausted
    )
    if reports_staleness:
        assert stale_seconds == pytest.approx(float(transcript_age_seconds or 0))
    else:
        assert stale_seconds is None
    if cand is not None:
        assert cand.new_veto_count == veto_count + 1
        assert cand.stale_minutes == (
            stale_seconds / 60.0 if stale_seconds is not None else None
        )


def test_phantom_veto_bounded_falls_through_to_crash_complete(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A LIVE, already_refused phantom at the veto cap falls through to a single
    CRASH_COMPLETE candidate stamped veto_cap_exhausted=True — no
    SENTINEL_STAGE_MISMATCH_VETOED candidate (#1449)."""
    from cw.reconcile import ProposedAction

    home = Path.home()
    worktree = tmp_path / "wt-bound-crash"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "bound-crash-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    sess.consecutive_sentinel_mismatch_vetoes = 2  # at cap
    _write_fresh_refused_transcript(home, worktree, "csid-bound-crash", now)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        now=now,
        config=OrchestratorConfig(sentinel_mismatch_veto_cap=2),
    )
    crash = next(
        c for c in candidates if c.proposed_action == ProposedAction.CRASH_COMPLETE
    )
    assert crash.veto_cap_exhausted is True
    assert crash.new_veto_count == 3
    assert not any(
        c.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
        for c in candidates
    )


def test_sentinel_mismatch_veto_cap_end_to_end_via_detect_and_act(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full N-tick simulation (cap=2): tick 1 vetoes (count->1), tick 2 vetoes
    (count->2), tick 3 falls through to CRASH_COMPLETE (#1449)."""
    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.fire_push_notification", lambda *_a, **_kw: None
    )
    from cw.reconcile import (
        ProposedAction,
        ReapCandidate,
        _act_on_phantom_candidates,
    )

    home = Path.home()
    worktree = tmp_path / "wt-veto-e2e"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "veto-e2e-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    _write_fresh_refused_transcript(home, worktree, "csid-veto-e2e", now)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="veto-e2e-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="veto-e2e-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    def _tick() -> list[ReapCandidate]:
        cands = detect_phantom_prefetched(
            state, phantom_set={sess.id}, now=now, config=config
        )
        call_and_drain(_act_on_phantom_candidates, state, cands, now=now, config=config)
        return cands

    # Tick 1 — veto, count -> 1.
    cands = _tick()
    assert any(
        c.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
        for c in cands
    )
    assert state.sessions[0].consecutive_sentinel_mismatch_vetoes == 1
    assert state.sessions[0].status == SessionStatus.ACTIVE

    # Tick 2 — veto, count -> 2.
    cands = _tick()
    assert any(
        c.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
        for c in cands
    )
    assert state.sessions[0].consecutive_sentinel_mismatch_vetoes == 2
    assert state.sessions[0].status == SessionStatus.ACTIVE

    # Tick 3 — veto exhausted, falls through to CRASH_COMPLETE (SIGNAL_ONLY).
    cands = _tick()
    assert any(c.proposed_action == ProposedAction.CRASH_COMPLETE for c in cands)
    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "veto-e2e-1")
    assert t.status == QueueItemStatus.BLOCKED_ON_USER


def test_sentinel_mismatch_veto_cap_exhaustion_emits_immediate_needs_attention(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the veto cap is exhausted under SIGNAL_ONLY, a session.needs_attention
    fires this tick with a push notification, the task routes to BLOCKED_ON_USER,
    and no daemon-stop / worktree removal occurs (#1449)."""
    from cw.reconcile import (
        ProposedAction,
        _act_on_phantom_candidates,
    )

    daemon = FakeNativeDaemonClient()
    monkeypatch.setattr("cw.reconcile._deps.get_native_daemon_client", lambda: daemon)
    push_calls: list[object] = []
    monkeypatch.setattr(
        "cw.reconcile._deps.fire_push_notification",
        lambda *a, **kw: push_calls.append((a, kw)),
    )
    home = Path.home()
    worktree = tmp_path / "wt-veto-attn"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "veto-attn-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    sess.consecutive_sentinel_mismatch_vetoes = 2  # at cap
    _write_fresh_refused_transcript(home, worktree, "csid-veto-attn", now)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="veto-attn-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="veto-attn-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    candidates = detect_phantom_prefetched(
        state, phantom_set={sess.id}, now=now, config=config
    )
    assert not any(
        c.proposed_action == ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
        for c in candidates
    )
    call_and_drain(
        _act_on_phantom_candidates, state, candidates, now=now, config=config
    )

    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "veto-attn-1")
    assert t.status == QueueItemStatus.BLOCKED_ON_USER

    events = read_events(
        consumer="test-veto-attn-1",
        event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
    )
    attn = [e for e in events if e.payload.get("session_id") == sess.id]
    assert len(attn) == 1
    assert attn[0].payload["new_veto_count"] == 3
    # #1449: the escalation payload's stale_minutes reflects the transcript's
    # actual staleness (helper stamps 30s behind now => 0.5 minutes), not the
    # ReapCandidate default of None.
    assert attn[0].payload["stale_minutes"] == pytest.approx(0.5)
    assert len(push_calls) == 1
    # Non-destructive escalation: SIGNAL_ONLY never stops the daemon on this
    # path (and reconcile no longer removes worktrees at all).
    assert daemon.stop_calls == []


def test_sentinel_mismatch_veto_escalation_fires_once_not_every_tick(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap-exhaustion escalation must be edge-triggered: a session that
    stays LIVE past its veto cap emits exactly one session.needs_attention /
    push across repeated ticks, and the persisted counter reads cap + 1
    (#1449)."""
    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
    )
    push_calls: list[object] = []
    monkeypatch.setattr(
        "cw.reconcile._deps.fire_push_notification",
        lambda *a, **kw: push_calls.append((a, kw)),
    )
    from cw.reconcile import _act_on_phantom_candidates

    home = Path.home()
    worktree = tmp_path / "wt-veto-once"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "veto-once-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    sess.consecutive_sentinel_mismatch_vetoes = 2  # at cap
    _write_fresh_refused_transcript(home, worktree, "csid-veto-once", now)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="veto-once-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="veto-once-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    for _ in range(3):
        cands = detect_phantom_prefetched(
            state, phantom_set={sess.id}, now=now, config=config
        )
        call_and_drain(_act_on_phantom_candidates, state, cands, now=now, config=config)

    events = read_events(
        consumer="test-veto-once-1",
        event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
    )
    attn = [e for e in events if e.payload.get("session_id") == sess.id]
    assert len(attn) == 1
    assert len(push_calls) == 1
    assert (
        state.sessions[0].consecutive_sentinel_mismatch_vetoes
        == config.sentinel_mismatch_veto_cap + 1
    )


def test_sentinel_mismatch_veto_falls_through_ordinary_first_veto_no_escalation(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ordinary first-ever veto (non-exhausted) under SIGNAL_ONLY emits only
    session.sentinel_stage_mismatch_vetoed — no session.needs_attention / push
    (#1449)."""
    daemon = FakeNativeDaemonClient()
    monkeypatch.setattr("cw.reconcile._deps.get_native_daemon_client", lambda: daemon)
    push_calls: list[object] = []
    monkeypatch.setattr(
        "cw.reconcile._deps.fire_push_notification",
        lambda *a, **kw: push_calls.append((a, kw)),
    )
    from cw.reconcile import _act_on_phantom_candidates, _detect_phantom_candidates

    home = Path.home()
    worktree = tmp_path / "wt-first-veto"
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    sess = _mk_phantom_daemon_session(
        "first-veto-1", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    _write_fresh_refused_transcript(home, worktree, "csid-first-veto", now)
    state = CwState(sessions=[sess])
    save_state(state)
    task = TicketTask(
        ticket_id="first-veto-1",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="first-veto-1",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    cands = _detect_phantom_candidates(
        state, phantom_set={sess.id}, now=now, config=config
    )
    call_and_drain(_act_on_phantom_candidates, state, cands, now=now, config=config)

    attn = read_events(
        consumer="test-first-veto-1",
        event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
    )
    assert [e for e in attn if e.payload.get("session_id") == sess.id] == []
    assert push_calls == []
    vetoed = read_events(
        consumer="test-first-veto-1-vetoed",
        event_types=[OrchestratorEventType.SESSION_SENTINEL_STAGE_MISMATCH_VETOED],
    )
    assert len(vetoed) == 1


def test_phantom_salvage_stamps_salvage_transcript_source(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RFC 0012 A3 (#1459): a phantom SALVAGE_COMPLETION routes through the door
    and stamps ``last_result_source == SALVAGE_TRANSCRIPT``."""
    from cw.models import LastResultSource
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client",
        FakeNativeDaemonClient,
    )
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-salv-src", started_at)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="phantom-salv-src",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="phantom-salv-src",
                )
            ]
        )
    )
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "phantom-salv-src"
    result = AutoDevResult.model_validate(payload)
    candidate = ReapCandidate(
        session_id="phantom-salv-src",
        proposed_action=ProposedAction.SALVAGE_COMPLETION,
        ticket_id="phantom-salv-src",
        salvage_result=result,
        salvage_csid="csid-phantom-salv-src",
        client="client-a",
        worktree_path=None,
    )

    call_and_drain(_act_on_phantom_candidates, state, [candidate], now=now)

    assert sess.status == SessionStatus.COMPLETED
    assert sess.last_result_source == LastResultSource.SALVAGE_TRANSCRIPT


def test_phantom_salvage_refused_by_door_skips_ticket_and_event(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RFC 0012 A3 (#1459): when the door refuses (a foreign terminal result is
    already recorded), the phantom salvage skips every accumulator append -- the
    ticket is not routed to COMPLETED and no SESSION_COMPLETED event fires."""
    from cw.models import LastResultSource
    from cw.reconcile import ProposedAction, ReapCandidate, _act_on_phantom_candidates

    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client",
        FakeNativeDaemonClient,
    )
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-salv-refused", started_at)
    foreign = {"status": "shipped", "foreign_authority": True}
    sess.last_result = foreign
    sess.last_result_source = LastResultSource.STOP_HOOK_HARVEST
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="phantom-salv-refused",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="phantom-salv-refused",
                )
            ]
        )
    )
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "phantom-salv-refused"
    result = AutoDevResult.model_validate(payload)
    candidate = ReapCandidate(
        session_id="phantom-salv-refused",
        proposed_action=ProposedAction.SALVAGE_COMPLETION,
        ticket_id="phantom-salv-refused",
        salvage_result=result,
        salvage_csid="csid-refused",
        client="client-a",
        worktree_path=None,
    )

    _, _, salvaged_ids, _, _ = call_and_drain(
        _act_on_phantom_candidates, state, [candidate], now=now
    )

    # Refused candidate excluded from salvaged ids.
    assert "phantom-salv-refused" not in salvaged_ids
    # Session left byte-identical: still ACTIVE, foreign result + source intact.
    assert sess.status == SessionStatus.ACTIVE
    assert sess.last_result == foreign
    assert sess.last_result_source == LastResultSource.STOP_HOOK_HARVEST
    # Task not routed to COMPLETED.
    store = load_dev_queue()
    t = next(t for t in store.tasks if t.ticket_id == "phantom-salv-refused")
    assert t.status == QueueItemStatus.RUNNING
    # No SESSION_COMPLETED event for the refused candidate.
    events = read_events(
        consumer="test-phantom-salv-refused",
        event_types=[OrchestratorEventType.SESSION_COMPLETED],
    )
    assert not any(
        e.payload.get("session_id") == "phantom-salv-refused" for e in events
    )


class TestActOnPhantomCandidatesSignalOnly:
    """Under signal_only, clean CRASH_COMPLETE phantoms → BLOCKED_ON_USER."""

    def test_signal_only_routes_clean_crash_to_blocked(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """signal_only: clean CRASH_COMPLETE → BLOCKED_ON_USER, not PENDING."""
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )

        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("so-phantom-1", "gone-ref")
        sess.name = "client-a/auto-dev/so-phantom-1"
        state = CwState(sessions=[sess])
        save_state(state)
        task = TicketTask(
            ticket_id="so-phantom-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="so-phantom-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        candidate = ReapCandidate(
            session_id="so-phantom-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="so-phantom-1",
            worktree_dirty=False,
            client="client-a",
        )

        reverted, _usage, _salvaged, _results, _ = call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
        )

        # Return list contains only PENDING-routed; BLOCKED_ON_USER excluded
        assert "so-phantom-1" not in reverted
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "so-phantom-1")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == ReapReason.PHANTOM_SURFACE.value

    def test_signal_only_dirty_worktree_still_blocked(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Dirty-worktree CRASH_COMPLETE: always BLOCKED_ON_USER (both policies)."""
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )

        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("dirty-phantom-1", "gone-ref")
        sess.name = "client-a/auto-dev/dirty-phantom-1"
        state = CwState(sessions=[sess])
        save_state(state)
        task = TicketTask(
            ticket_id="dirty-phantom-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="dirty-phantom-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        candidate = ReapCandidate(
            session_id="dirty-phantom-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="dirty-phantom-1",
            worktree_dirty=True,
            client="client-a",
        )

        # Both signal_only and auto produce BLOCKED_ON_USER for dirty-worktree
        reverted, _usage, _salvaged, _results, _ = call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
        )

        assert "dirty-phantom-1" not in reverted
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "dirty-phantom-1")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_auto_policy_phantom_reverts_to_pending(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """AUTO policy: clean CRASH_COMPLETE → PENDING (regression guard)."""
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )

        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("auto-phantom-1", "gone-ref")
        sess.name = "client-a/auto-dev/auto-phantom-1"
        state = CwState(sessions=[sess])
        save_state(state)
        task = TicketTask(
            ticket_id="auto-phantom-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="auto-phantom-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        candidate = ReapCandidate(
            session_id="auto-phantom-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="auto-phantom-1",
            worktree_dirty=False,
            client="client-a",
        )

        reverted, _usage, _salvaged, _results, _ = call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=_auto_config(),
        )

        assert "auto-phantom-1" in reverted
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "auto-phantom-1")
        assert t.status == QueueItemStatus.PENDING


def _seed_phantom_task(ticket_id: str) -> CwState:
    """Seed one RUNNING task + its DAEMON phantom session; return the state."""
    sess = _mk_session(ticket_id, "gone-ref")
    sess.name = f"client-a/auto-dev/{ticket_id}"
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=ticket_id,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=ticket_id,
                )
            ]
        )
    )
    return state


class TestUnresolvedSubagentSpawnDisposition:
    """#1646: a crash with an unresolved subagent spawn parks distinguishably.

    The generic ``phantom_surface`` disposition cannot tell "the surface
    vanished" from "the worker died with a sub-agent spawn still in flight" —
    the latter means committed work may exist behind a verification tail that
    never ran. These tests pin the distinct reason, and the deliberate
    ``reap_policy: auto`` override that keeps this class from being silently
    retried.
    """

    def test_signal_only_routes_unresolved_spawn_crash_to_distinct_disposition(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Clean crash + unresolved spawn → the new reason, not phantom_surface."""
        from cw.reconcile import (
            _UNRESOLVED_SUBAGENT_SPAWN_REASON,
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
        state = _seed_phantom_task("uss-phantom-1")

        candidate = ReapCandidate(
            session_id="uss-phantom-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="uss-phantom-1",
            worktree_dirty=False,
            client="client-a",
            unresolved_subagent_spawn=True,
        )

        reverted, _usage, _salvaged, _results, _ = call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
        )

        assert "uss-phantom-1" not in reverted
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "uss-phantom-1")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == _UNRESOLVED_SUBAGENT_SPAWN_REASON
        assert t.disposition != ReapReason.PHANTOM_SURFACE.value

    def test_signal_only_plain_crash_still_uses_phantom_surface(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A flagged and an unflagged candidate in one tick get distinct reasons.

        Regression guard on the disposition split: ``_route_phantom_by_policy``
        previously applied a single disposition to the whole batch, so a naive
        implementation would stamp both tickets with whichever reason won.
        """
        from cw.reconcile import (
            _UNRESOLVED_SUBAGENT_SPAWN_REASON,
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        flagged = _mk_session("uss-mixed-flagged", "gone-ref")
        flagged.name = "client-a/auto-dev/uss-mixed-flagged"
        plain = _mk_session("uss-mixed-plain", "gone-ref")
        plain.name = "client-a/auto-dev/uss-mixed-plain"
        state = CwState(sessions=[flagged, plain])
        save_state(state)
        save_dev_queue(
            DevQueueStore(
                tasks=[
                    TicketTask(
                        ticket_id=tid,
                        client="client-a",
                        status=QueueItemStatus.RUNNING,
                        session_id=tid,
                    )
                    for tid in ("uss-mixed-flagged", "uss-mixed-plain")
                ]
            )
        )

        candidates = [
            ReapCandidate(
                session_id="uss-mixed-flagged",
                proposed_action=ProposedAction.CRASH_COMPLETE,
                ticket_id="uss-mixed-flagged",
                worktree_dirty=False,
                client="client-a",
                unresolved_subagent_spawn=True,
            ),
            ReapCandidate(
                session_id="uss-mixed-plain",
                proposed_action=ProposedAction.CRASH_COMPLETE,
                ticket_id="uss-mixed-plain",
                worktree_dirty=False,
                client="client-a",
            ),
        ]

        call_and_drain(
            _act_on_phantom_candidates,
            state,
            candidates,
            now=now,
            config=OrchestratorConfig(),
        )

        by_id = {t.ticket_id: t for t in load_dev_queue().tasks}
        assert (
            by_id["uss-mixed-flagged"].disposition == _UNRESOLVED_SUBAGENT_SPAWN_REASON
        )
        assert by_id["uss-mixed-plain"].disposition == ReapReason.PHANTOM_SURFACE.value

    def test_dirty_worktree_with_unresolved_spawn_uses_distinct_disposition(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Dirty + unresolved spawn → the new reason wins over ``dirty_worktree``.

        Both facts are true; the unresolved spawn is the more specific and more
        actionable one (it names *why* the tail never ran), so it takes
        precedence in the single disposition slot.
        """
        from cw.reconcile import (
            _UNRESOLVED_SUBAGENT_SPAWN_REASON,
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
        state = _seed_phantom_task("uss-dirty-1")

        candidate = ReapCandidate(
            session_id="uss-dirty-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="uss-dirty-1",
            worktree_dirty=True,
            client="client-a",
            unresolved_subagent_spawn=True,
        )

        call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
        )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "uss-dirty-1")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == _UNRESOLVED_SUBAGENT_SPAWN_REASON

    def test_dirty_worktree_without_unresolved_spawn_keeps_dirty_reason(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Regression guard: an ordinary dirty crash keeps ``dirty_worktree``."""
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )
        from cw.reconcile._shared import _DIRTY_WORKTREE_REASON

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
        state = _seed_phantom_task("uss-dirty-plain")

        candidate = ReapCandidate(
            session_id="uss-dirty-plain",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="uss-dirty-plain",
            worktree_dirty=True,
            client="client-a",
        )

        call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
        )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "uss-dirty-plain")
        assert t.disposition == _DIRTY_WORKTREE_REASON

    def test_unresolved_spawn_with_veto_cap_exhausted_still_escalates(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The override keeps #1449's cap-exhausted escalation parity.

        The new branch short-circuits before the SIGNAL_ONLY branch that
        normally collects these, so it has to carry the escalation itself —
        otherwise flagging a candidate as an unresolved spawn would silently
        cost it the immediate operator page it would have got as an ordinary
        phantom.
        """
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
        state = _seed_phantom_task("uss-veto-1")

        candidate = ReapCandidate(
            session_id="uss-veto-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="uss-veto-1",
            worktree_dirty=False,
            client="client-a",
            unresolved_subagent_spawn=True,
            veto_cap_exhausted=True,
            new_veto_count=3,
        )

        call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
        )

        # The escalation path persists the bumped counter onto the session.
        assert state.sessions[0].consecutive_sentinel_mismatch_vetoes == 3
        events = read_events(
            consumer="test-uss-veto",
            event_types=[OrchestratorEventType.SESSION_NEEDS_ATTENTION],
        )
        assert any(e.payload.get("session_id") == "uss-veto-1" for e in events)

    def test_signal_only_unresolved_spawn_overrides_reap_policy_auto(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A ``reap_policy: auto`` lane still parks this crash class.

        Operator decision (#1646 pre-flight resolution 3): ``auto`` is opt-in
        per lane and this crash class is rare, but silently reverting a session
        that has committed work behind a skipped verification tail compounds
        exactly the failure the ticket exists to catch. So the override bypasses
        ``resolve_reap_policy`` entirely rather than deferring to the lane.
        """
        from cw.reconcile import (
            _UNRESOLVED_SUBAGENT_SPAWN_REASON,
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
        state = _seed_phantom_task("uss-auto-1")

        candidate = ReapCandidate(
            session_id="uss-auto-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="uss-auto-1",
            worktree_dirty=False,
            client="client-a",
            unresolved_subagent_spawn=True,
        )

        reverted, _usage, _salvaged, _results, _ = call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=_auto_config(),
        )

        # Would be reverted to PENDING under auto without the override.
        assert "uss-auto-1" not in reverted
        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "uss-auto-1")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER
        assert t.disposition == _UNRESOLVED_SUBAGENT_SPAWN_REASON

    def test_unresolved_spawn_override_does_not_touch_resolve_reap_policy(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The override short-circuits before the policy lookup even runs.

        Pinned explicitly because "route it to BLOCKED_ON_USER anyway" could
        also be written *after* the lookup — which would leave the AUTO branch
        one refactor away from reclaiming the candidate.
        """
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )

        def _boom(*_args: object, **_kwargs: object) -> ReapPolicy:
            msg = "resolve_reap_policy must not be consulted for this class"
            raise AssertionError(msg)

        monkeypatch.setattr("cw.reconcile.phantom.core.resolve_reap_policy", _boom)

        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
        state = _seed_phantom_task("uss-nopolicy-1")

        candidate = ReapCandidate(
            session_id="uss-nopolicy-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="uss-nopolicy-1",
            worktree_dirty=False,
            client="client-a",
            unresolved_subagent_spawn=True,
        )

        call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=_auto_config(),
        )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "uss-nopolicy-1")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER

    def test_merged_ticket_completes_despite_unresolved_spawn(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The merged-PR fast path still wins — the work already landed.

        Guards the ordering of the new override against the #637 fast path: a
        confirmed-merged ticket must complete regardless of how its session
        died, so the override must be added *after* that check, not before.
        """
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
        state = _seed_phantom_task("uss-merged-1")

        candidate = ReapCandidate(
            session_id="uss-merged-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="uss-merged-1",
            worktree_dirty=False,
            client="client-a",
            unresolved_subagent_spawn=True,
        )

        call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
            merged_ticket_ids=frozenset({"uss-merged-1"}),
        )

        t = next(t for t in load_dev_queue().tasks if t.ticket_id == "uss-merged-1")
        assert t.status == QueueItemStatus.COMPLETED
        assert t.disposition == "shipped"

    def test_ticketless_unresolved_spawn_still_completes_terminal(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A ticket-less DAEMON crash (an ad-hoc worker with no ticket)
        with an unresolved spawn still reaches a terminal session state.

        There is no dev-queue row to park such a candidate under, so the
        override must not unconditionally swallow it — that left the session
        live forever, re-detected as phantom on every future reconcile tick
        with no escalation (#1646 review MUST_FIX). It must fall through to
        ordinary policy resolution instead, exactly like it did before #1646
        existed: under ``reap_policy: auto`` that means the normal AUTO branch
        marks the session COMPLETED/CRASHED.
        """
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("uss-noticket-1", "gone-ref")
        sess.name = "client-a/impl"
        state = CwState(sessions=[sess])
        save_state(state)

        candidate = ReapCandidate(
            session_id="uss-noticket-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id=None,
            worktree_dirty=False,
            client="client-a",
            unresolved_subagent_spawn=True,
        )

        call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=_auto_config(),
        )

        updated = next(s for s in state.sessions if s.id == "uss-noticket-1")
        assert updated.status == SessionStatus.COMPLETED
        assert updated.completed_reason == CompletionReason.CRASHED
        assert updated.reap_reason == ReapReason.PHANTOM_SURFACE


def test_detect_phantom_candidates_reads_unresolved_spawn_from_worktree(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1646: a real stamped cw-context.json flows into the candidate flag."""

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    wt = tmp_path / "wt-unresolved-spawn"
    (wt / ".claude").mkdir(parents=True)
    (wt / ".claude" / "cw-context.json").write_text(
        json.dumps({"schema_version": 5, "agent_spawn_stamp": {"unresolved_count": 1}}),
        encoding="utf-8",
    )
    sess = _mk_phantom_daemon_session("phantom-uss-1", started_at, worktree_path=wt)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    candidates = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        now=started_at,
    )

    assert len(candidates) == 1
    assert candidates[0].unresolved_subagent_spawn is True
    # Detect phase stays read-only.
    assert _state_queue_snapshot() == snap


def test_detect_phantom_candidates_unresolved_spawn_false_without_stamp(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worktree that is simply gone → False, and the tick does not crash.

    The fail-open acceptance criterion at the detect layer: an inaccessible
    worktree must classify as an ordinary phantom, never block the sweep.
    """

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session(
        "phantom-uss-2", started_at, worktree_path=tmp_path / "never-existed"
    )
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = detect_phantom_prefetched(
        state,
        phantom_set={sess.id},
        now=started_at,
    )

    assert len(candidates) == 1
    assert candidates[0].unresolved_subagent_spawn is False


def test_gone_worktree_still_parks_as_plain_phantom_surface(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1646 fail-open at the disposition layer: no evidence → phantom_surface."""
    from cw.reconcile import (
        ProposedAction,
        ReapCandidate,
        _act_on_phantom_candidates,
    )

    monkeypatch.setattr(
        "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
    )
    now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)
    state = _seed_phantom_task("uss-gone-wt")

    candidate = ReapCandidate(
        session_id="uss-gone-wt",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="uss-gone-wt",
        worktree_dirty=False,
        client="client-a",
        worktree_path=None,
        unresolved_subagent_spawn=False,
    )

    call_and_drain(
        _act_on_phantom_candidates,
        state,
        [candidate],
        now=now,
        config=OrchestratorConfig(),
    )

    t = next(t for t in load_dev_queue().tasks if t.ticket_id == "uss-gone-wt")
    assert t.status == QueueItemStatus.BLOCKED_ON_USER
    assert t.disposition == ReapReason.PHANTOM_SURFACE.value


# ---------------------------------------------------------------------------
# SESSION_REAP_PROPOSED emission tests (GitHub #555)
# ---------------------------------------------------------------------------


class TestActOnPhantomCandidatesPerLane:
    """Per-lane reap_policy overrides global for phantom candidates."""

    def test_lane_auto_global_signal_phantom_reverts(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Lane AUTO + global SIGNAL_ONLY: clean CRASH_COMPLETE → PENDING."""
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        _fast_ph_client = _client_with_lane(
            "client-a",
            "fast",
            reap_policy=ReapPolicy.AUTO,
            workspace_path=tmp_path / "ws",
        )
        monkeypatch.setattr(
            "cw.reconcile._deps.load_effective_clients",
            lambda: {"client-a": _fast_ph_client},
        )

        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("lane-auto-ph-1", "gone-ref")
        sess.name = "client-a/auto-dev/lane-auto-ph-1"
        state = CwState(sessions=[sess])
        save_state(state)
        task = TicketTask(
            ticket_id="lane-auto-ph-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="lane-auto-ph-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        candidate = ReapCandidate(
            session_id="lane-auto-ph-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="lane-auto-ph-1",
            worktree_dirty=False,
            client="client-a",
            lane="fast",
        )

        reverted, _usage, _salvaged, _results, _ = call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=OrchestratorConfig(),
        )

        assert "lane-auto-ph-1" in reverted
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "lane-auto-ph-1")
        assert t.status == QueueItemStatus.PENDING

    def test_lane_signal_global_auto_phantom_blocked(
        self,
        tmp_config_dir: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Lane SIGNAL_ONLY + global AUTO: clean CRASH_COMPLETE → BLOCKED_ON_USER."""
        from cw.reconcile import (
            ProposedAction,
            ReapCandidate,
            _act_on_phantom_candidates,
        )

        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", FakeNativeDaemonClient
        )
        _slow_ph_client = _client_with_lane(
            "client-a",
            "slow",
            reap_policy=ReapPolicy.SIGNAL_ONLY,
            workspace_path=tmp_path / "ws",
        )
        monkeypatch.setattr(
            "cw.reconcile._deps.load_effective_clients",
            lambda: {"client-a": _slow_ph_client},
        )

        now = datetime(2026, 1, 1, 0, 20, 0, tzinfo=UTC)

        sess = _mk_session("lane-sig-ph-1", "gone-ref")
        sess.name = "client-a/auto-dev/lane-sig-ph-1"
        state = CwState(sessions=[sess])
        save_state(state)
        task = TicketTask(
            ticket_id="lane-sig-ph-1",
            client="client-a",
            status=QueueItemStatus.RUNNING,
            session_id="lane-sig-ph-1",
        )
        save_dev_queue(DevQueueStore(tasks=[task]))

        candidate = ReapCandidate(
            session_id="lane-sig-ph-1",
            proposed_action=ProposedAction.CRASH_COMPLETE,
            ticket_id="lane-sig-ph-1",
            worktree_dirty=False,
            client="client-a",
            lane="slow",
        )

        reverted, _usage, _salvaged, _results, _ = call_and_drain(
            _act_on_phantom_candidates,
            state,
            [candidate],
            now=now,
            config=_auto_config(),
        )

        assert "lane-sig-ph-1" not in reverted
        store = load_dev_queue()
        t = next(t for t in store.tasks if t.ticket_id == "lane-sig-ph-1")
        assert t.status == QueueItemStatus.BLOCKED_ON_USER


def test_reconcile_crashed_phantom_salvage_corrects_inflated_scope(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_git_repo: Callable[..., Path],
) -> None:
    """#1487: the phantom sweep's salvage lands git-verified scope numbers."""
    home = Path.home()
    worktree = _make_stale_base_repo(make_git_repo, "wt-phantom-scope")
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)

    sess = _mk_headless_daemon_session(
        "salv-scope", worktree, started_at, surface_ref="gone-ref"
    )
    payload = _inflate_scope(_shipped_salvage_payload())
    payload["ticket_id"] = "salv-scope"
    _write_salvage_transcript(
        home, worktree, "claude-uuid-scope", payload, surface_ref="gone-ref"
    )
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="salv-scope",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id="salv-scope",
                )
            ]
        )
    )
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    with freezegun.freeze_time(now):
        reconcile()

    reloaded = next(s for s in load_state().sessions if s.id == "salv-scope")
    assert reloaded.last_result is not None
    assert reloaded.last_result["scope"]["files"] == SCOPE_GUARD_FILES
    assert reloaded.last_result["scope"]["lines_actual"] == SCOPE_GUARD_LINES


def test_phantom_queue_mutations_merged_crash_forces_finalize_stage(
    tmp_config_dir: Path,
) -> None:
    """#1629: the merged-crash salvage branch forces stage to FINALIZE and
    leaves stage_high_water alone.

    Why the private function: driving the whole phantom sweep to reach this
    one branch needs a live daemon roster, a stale session, and a merged-PR
    stub; calling ``_apply_phantom_queue_mutations`` directly matches the
    convention already used by the idle-mutation disposition tests and keeps
    the assertion pinned on the branch under test.
    """
    from cw.reconcile._shared import ProposedAction, ReapCandidate
    from cw.reconcile.phantom import _apply_phantom_queue_mutations

    task = TicketTask(
        ticket_id="ph-salvage-stage",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="ph-salvage-stage",
        stage=Stage.REVIEW,
        stage_high_water=Stage.REVIEW,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="ph-salvage-stage",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="ph-salvage-stage",
        client="client-a",
    )
    merged_completed_ids: list[str] = []

    _apply_phantom_queue_mutations(
        {}, [], [candidate], [], [], {}, set(), [], merged_completed_ids
    )

    assert merged_completed_ids == ["ph-salvage-stage"]
    t = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-salvage-stage")
    assert t.status == QueueItemStatus.COMPLETED
    assert t.disposition == "shipped"
    assert t.stage == Stage.FINALIZE
    assert t.stage_high_water == Stage.REVIEW


def test_merged_crash_shipped_never_charges_unproductive(
    tmp_config_dir: Path,
) -> None:
    """#1750: a merged-PR terminal salvage must never be charged an attempt.

    This branch has no sentinel to classify (the PR URL is not even in hand),
    so it hardcodes unproductive=False. Charging it would penalise the single
    most productive outcome the pipeline has.
    """
    from cw.reconcile._shared import ProposedAction, ReapCandidate
    from cw.reconcile.phantom import _apply_phantom_queue_mutations

    task = TicketTask(
        ticket_id="ph-1750-merged",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="ph-1750-merged",
        stage=Stage.REVIEW,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    candidate = ReapCandidate(
        session_id="ph-1750-merged",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="ph-1750-merged",
        client="client-a",
    )
    merged_completed_ids: list[str] = []

    _apply_phantom_queue_mutations(
        {}, [], [candidate], [], [], {}, set(), [], merged_completed_ids
    )

    t = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-1750-merged")
    assert t.status == QueueItemStatus.COMPLETED
    assert t.disposition == "shipped"
    assert t.unproductive_attempts == 0


def test_phantom_revert_skips_same_ticket_row_carrying_usage_limit_act(
    tmp_config_dir: Path,
) -> None:
    """#2324: a same-ticket phantom never reverts the row carrying an act.

    Two RUNNING rows share a bare ticket id (the duplicate-row / cross-client
    collision #2219 names). One carries the mid-turn usage-limit act's
    write-ahead intent; the other belongs to a genuinely crashed phantom
    whose ticket id lands in ``revert_set``. The sweep must revert only the
    phantom's row and leave the act row RUNNING with its intent intact.
    """
    from cw.reconcile._shared import ProposedAction, ReapCandidate
    from cw.reconcile.phantom import _apply_phantom_queue_mutations

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    ticket_id = "ph-2324-dup"
    intent = UsageLimitAct(
        session_id="act-sess",
        branch="auto",
        started_at=started_at,
        reset_at=None,
        until=started_at + timedelta(hours=1),
    )
    act_row = TicketTask(
        ticket_id=ticket_id,
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="act-sess",
        usage_limit_act=intent,
    )
    crash_row = TicketTask(
        ticket_id=ticket_id,
        client="client-b",
        status=QueueItemStatus.RUNNING,
        session_id="crash-sess",
    )
    save_dev_queue(DevQueueStore(tasks=[act_row, crash_row]))
    crash_sess = _mk_phantom_daemon_session("crash-sess", started_at)
    candidate = ReapCandidate(
        session_id="crash-sess",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id=ticket_id,
        client="client-b",
    )
    ticket_ids_to_revert: list[str] = []

    _apply_phantom_queue_mutations(
        {crash_sess.id: crash_sess},
        [candidate],
        [],
        [],
        [],
        {},
        set(),
        ticket_ids_to_revert,
        [],
    )

    tasks = load_dev_queue().tasks
    kept = next(t for t in tasks if t.client == "client-a")
    reverted = next(t for t in tasks if t.client == "client-b")
    assert kept.status is QueueItemStatus.RUNNING
    assert kept.session_id == "act-sess"
    assert kept.usage_limit_act == intent
    assert reverted.status is QueueItemStatus.PENDING
    assert reverted.session_id is None
    assert ticket_ids_to_revert == [ticket_id]


def test_salvaged_completion_with_commits_is_productive(tmp_config_dir: Path) -> None:
    """#1750: the salvaged branch DOES have a real sentinel, so it classifies it."""
    from cw.auto_dev_result import AutoDevResult
    from cw.reconcile.phantom import _apply_phantom_queue_mutations

    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "ph-1750-salv"
    result = AutoDevResult.model_validate(payload)
    assert result.commits, "fixture must carry commits for this to be meaningful"

    task = TicketTask(
        ticket_id="ph-1750-salv",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="ph-1750-salv",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    _apply_phantom_queue_mutations(
        {}, [], [], [], ["ph-1750-salv"], {"ph-1750-salv": result}, set(), [], []
    )

    t = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-1750-salv")
    assert t.status != QueueItemStatus.RUNNING
    assert t.unproductive_attempts == 0


def test_salvaged_completion_with_no_evidence_is_unproductive(
    tmp_config_dir: Path,
) -> None:
    """#1750: a salvaged sentinel showing no work done IS charged."""
    from cw.auto_dev_result import AutoDevResult
    from cw.reconcile.phantom import _apply_phantom_queue_mutations

    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "ph-1750-empty"
    payload["commits"] = []
    payload["review"] = {"must_fix_initial": 0, "should_fix": 0, "fix_cycles_used": 0}
    result = AutoDevResult.model_validate(payload)

    task = TicketTask(
        ticket_id="ph-1750-empty",
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id="ph-1750-empty",
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    _apply_phantom_queue_mutations(
        {}, [], [], [], ["ph-1750-empty"], {"ph-1750-empty": result}, set(), [], []
    )

    t = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-1750-empty")
    assert t.unproductive_attempts == 1


def _salvage_unproductive_attempts(tid: str, payload: dict[str, object]) -> int:
    """Salvage *payload* for a RUNNING row and return its charged counter."""
    from cw.auto_dev_result import AutoDevResult
    from cw.reconcile.phantom import _apply_phantom_queue_mutations

    result = AutoDevResult.model_validate(payload)
    task = TicketTask(
        ticket_id=tid,
        client="client-a",
        status=QueueItemStatus.RUNNING,
        session_id=tid,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))

    _apply_phantom_queue_mutations({}, [], [], [], [tid], {tid: result}, set(), [], [])

    row = next(t for t in load_dev_queue().tasks if t.ticket_id == tid)
    return row.unproductive_attempts


def test_salvaged_ambiguity_park_is_not_charged(tmp_config_dir: Path) -> None:
    """#2695: a human-input park salvaged on the phantom path does not charge."""
    tid = "ph-2695-amb"
    payload = _make_terminal_payload("ambiguities_pending_resolution", tid)

    assert _salvage_unproductive_attempts(tid, payload) == 0


def test_salvaged_operator_unavailable_block_is_not_charged(
    tmp_config_dir: Path,
) -> None:
    """#2695: the blocker-reason arm of the shared classifier, phantom path."""
    tid = "ph-2695-opu"
    payload = _make_terminal_payload("merge_gate_blocked", tid)
    payload["blocker"] = {
        "stage": "stage4a_merge_gate",
        "reason": "operator_unavailable",
    }
    # The builder seeds ["sha1"]; empty it so the claim carries no progress
    # evidence and only the blocker reason can exempt it.
    payload["commits"] = []

    assert _salvage_unproductive_attempts(tid, payload) == 0


def test_salvaged_plan_pending_approval_still_charges(tmp_config_dir: Path) -> None:
    """#2695 R5: plan_pending_approval still charges through the shared extractor."""
    tid = "ph-2695-plan"
    payload = _make_terminal_payload("plan_pending_approval", tid)

    assert _salvage_unproductive_attempts(tid, payload) == 1


# --- GitHub #1762: staged-terminal-sentinel phantom gap -----------------------
#
# Issue #536 left ``_detect_phantom_candidates`` with an unconditional
# ``if _has_terminal_sentinel(session): continue`` -- a phantom whose
# ``session.last_result`` already carried a terminal-*shaped* dict produced NO
# candidate of any kind, on every tick, forever. ``session.status`` is flipped
# to COMPLETED only by the Stop hook (cli/stop_hook/), which a crashed daemon
# never reaches, so the owning dev-queue row stayed RUNNING with no automated
# recovery path regardless of ``reap_policy``.
#
# #1470's stalled-sweep COMPLETE_FOREIGN_RESULT already rescues the *headless,
# validatable* subset of that population, so the gap that actually survives is
# the complement: a terminal-shaped payload no validator accepts, and any
# session ``_is_headless`` returns False for. #1762 closes both by making the
# phantom sweep independently sufficient rather than dependent on that sweep's
# narrower reach.


def _mk_terminal_result_phantom(
    sid: str,
    *,
    last_result: dict[str, object],
    worktree: Path | None = None,
) -> Session:
    """Phantom DAEMON session (never Stop-hooked) carrying *last_result*."""
    sess = _mk_phantom_daemon_session(
        sid,
        datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        surface_ref="gone-ref",
        worktree_path=worktree,
    )
    sess.last_result = last_result
    return sess


def test_detect_phantom_routes_staged_terminal_result(
    tmp_config_dir: Path,
) -> None:
    """#1762: a reconstructable terminal ``last_result`` becomes a routed candidate.

    Pre-#1762 the ``_has_terminal_sentinel`` gate produced no candidate at all,
    so ``reap_policy`` was never consulted and the row never moved.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "ph-1762-detect"
    sess = _mk_terminal_result_phantom("ph-1762-detect", last_result=payload)
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))
    snap = _state_queue_snapshot()

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        now=datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC),
    )

    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.ROUTE_EMITTED_SENTINEL
    routed = candidates[0].routed_sentinel
    assert isinstance(routed, AutoDevResult)
    assert routed.status == "shipped"
    # Purity: detection makes zero writes.
    assert _state_queue_snapshot() == snap


def test_detect_phantom_routes_staged_blocked_result(
    tmp_config_dir: Path,
) -> None:
    """#1762: the parser-synthesized blocked shape routes too, not just AutoDevResult.

    ``BlockedResult`` (``status="blocked"`` with no ``schema_version``) is
    terminal-shaped for ``_has_terminal_sentinel``, so it hit the same permanent
    skip. Reconstruction must span the whole discriminated union.
    """
    from cw.auto_dev_result import BlockedResult
    from cw.reconcile import ProposedAction, _detect_phantom_candidates

    sess = _mk_terminal_result_phantom(
        "ph-1762-blocked", last_result=_blocked_result_payload()
    )
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        now=datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC),
    )

    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.ROUTE_EMITTED_SENTINEL
    assert isinstance(candidates[0].routed_sentinel, BlockedResult)


def test_worker_phantom_with_terminal_result_completes_without_queue_write(
    tmp_config_dir: Path,
) -> None:
    """#1762: the routing branch is deliberately not DAEMON-gated, and is safe.

    A ticketless worker is named ``client/purpose``; ``ticket_id_for_session`` only
    resolves ``auto-dev/<id>`` names, so its routed candidate carries no
    ``ticket_id`` and ``_apply_phantom_routed_mutations`` never reaches
    ``_apply_sentinel_to_task`` -- the dev queue stays byte-identical even when
    a RUNNING row shares the payload's ticket. The completion is still recorded
    with the accurate reason: the session demonstrably emitted a terminal
    result, so NORMAL rather than the CRASHED the ``CRASH_COMPLETE`` fallback
    (pinned by ``test_detect_phantom_candidates_worker_crash_no_ticket``)
    would have stamped over it.
    """
    from cw.config import dev_queue_file
    from cw.reconcile import ProposedAction, _detect_phantom_candidates
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "ph-1762-user"
    sess = Session(
        id="phantom-user-terminal",
        name="client-a/impl",  # no auto-dev/ prefix → no ticket_id
        client="client-a",
        purpose=SessionPurpose.IMPL,
        status=SessionStatus.ACTIVE,
        workspace_path=Path("/tmp/ws"),
        surface_ref="dead-ref",
        started_at=started_at,
        last_result=payload,
    )
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="ph-1762-user",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=sess.id,
                )
            ]
        )
    )
    queue_before = dev_queue_file().read_bytes()

    now = started_at + timedelta(hours=1)
    candidates = _detect_phantom_candidates(state, phantom_set={sess.id}, now=now)

    assert len(candidates) == 1
    assert candidates[0].proposed_action == ProposedAction.ROUTE_EMITTED_SENTINEL
    assert candidates[0].ticket_id is None

    accepted = _apply_phantom_routed_mutations({sess.id: sess}, candidates, now=now)

    assert accepted == candidates
    assert sess.status == SessionStatus.COMPLETED
    assert sess.completed_reason == CompletionReason.NORMAL
    assert sess.reap_reason == ReapReason.PHANTOM_SURFACE
    routed = candidates[0].routed_sentinel
    assert routed is not None
    assert sess.last_result == routed.model_dump(mode="json")
    # The queue was never touched: the RUNNING row is unchanged.
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-1762-user")
    assert task.status == QueueItemStatus.RUNNING
    assert dev_queue_file().read_bytes() == queue_before


def test_detect_phantom_already_refused_terminal_result_falls_through(
    tmp_config_dir: Path,
) -> None:
    """#1762: the #1149 refusal latch still wins over the new routing branch.

    ``_apply_phantom_routed_mutations`` stamps ``sentinel_advance_refused`` into
    ``last_result`` when the staged authority declines the route. Re-offering the
    same doomed candidate on the next tick would loop forever, so the latch must
    be checked ahead of reconstruction and the session must fall through to the
    ordinary crash pipeline.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates
    from cw.reconcile._shared import _SENTINEL_ADVANCE_REFUSED_KEY

    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "ph-1762-refused"
    payload[_SENTINEL_ADVANCE_REFUSED_KEY] = True
    sess = _mk_terminal_result_phantom("ph-1762-refused", last_result=payload)
    # #2405: the already_refused fall-through is vetoed until the attempt cap is
    # spent; start past the default cap to reach the crash pipeline directly.
    sess.consecutive_sentinel_mismatch_vetoes = (
        OrchestratorConfig().sentinel_mismatch_veto_cap + 1
    )
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(DevQueueStore(tasks=[]))

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={sess.id},
        now=datetime(2026, 1, 1, 1, 0, 0, tzinfo=UTC),
    )

    assert [c.proposed_action for c in candidates] == [ProposedAction.CRASH_COMPLETE]


def _non_headless_terminal_phantom_fixture(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ticket_id: str,
    last_result: dict[str, object],
) -> datetime:
    """Persist a non-headless phantom carrying *last_result*, plus its RUNNING row.

    Deliberately writes no ``cw-context.json``, so ``_is_headless`` is False and
    #1470's stalled-sweep COMPLETE_FOREIGN_RESULT never sees the session --
    isolating the phantom sweep as the only sweep that can recover it.
    Returns the ``now`` the caller should freeze ``reconcile()`` at.
    """
    worktree = tmp_path / f"wt-{ticket_id}"
    worktree.mkdir(parents=True, exist_ok=True)
    # A plain directory is not a git worktree, so the real dirty check would
    # park it (#2662); stub it clean, which is not the condition under test.
    stub_worktree_probe(monkeypatch)
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

    sess = _mk_terminal_result_phantom(
        ticket_id, last_result=last_result, worktree=worktree
    )
    sess.name = f"client-a/auto-dev/{ticket_id}"
    # The staged authority resolves the sentinel's stage_reached against the
    # client's declared pipeline; without one every sentinel is unresolvable and
    # refused, which is not the condition under test.
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    # A second, genuinely-live session keeps the daemon roster non-empty so the
    # transient-outage guard does not abort the sweep.
    alive = _mk_session("alive", surface_ref="live-ref")
    save_state(CwState(sessions=[sess, alive]))
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id=ticket_id,
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    session_id=ticket_id,
                )
            ]
        )
    )
    monkeypatch.setattr(
        "cw.reconcile.core._claude_agents_json",
        lambda: [{"sessionId": "live-ref"}],
    )
    monkeypatch.setattr(
        "cw.reconcile._deps.pr_is_merged_for_ticket",
        lambda _tid, **_kw: (False, True),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.get_client",
        lambda name: ClientConfig(name=name, workspace_path=tmp_path / "ws"),
    )
    monkeypatch.setattr(
        "cw.reconcile._shared._worktree_evidence.unsaved_work_reason",
        lambda _c, _b, **_kw: None,
    )
    return started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)


def test_reconcile_terminal_phantom_completes_under_auto_policy(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1762: the ticket's literal reproduction, end to end across several ticks.

    A RUNNING row whose session is absent from the daemon roster under
    ``reap_policy: auto``, ticked repeatedly. Pre-#1762 the row stayed RUNNING
    on every tick: the ``_has_terminal_sentinel`` gate bypassed the candidate
    pipeline and the session is not headless, so #1470's stalled sweep never saw
    it either.
    """
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "ph-1762-auto"
    now = _non_headless_terminal_phantom_fixture(
        tmp_config_dir,
        tmp_path,
        monkeypatch,
        ticket_id="ph-1762-auto",
        last_result=payload,
    )
    monkeypatch.setattr("cw.reconcile.core.load_orchestrator_config", _auto_config)

    for tick in range(3):
        with freezegun.freeze_time(now + timedelta(seconds=60 * tick)):
            reconcile()

    reloaded = next(s for s in load_state().sessions if s.id == "ph-1762-auto")
    assert reloaded.status == SessionStatus.COMPLETED
    assert reloaded.completed_reason == CompletionReason.NORMAL
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-1762-auto")
    assert task.status == QueueItemStatus.COMPLETED
    reverted = read_events(
        consumer="test-1762-auto",
        event_types=[OrchestratorEventType.SESSION_PHANTOM_REVERTED],
    )
    assert reverted == []


def test_reconcile_terminal_phantom_completes_under_signal_only(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1762: the fix is constructive completion, so ``signal_only`` does not gate it.

    ``ROUTE_EMITTED_SENTINEL`` is positive evidence, not a destructive reap --
    ``_route_phantom_by_policy`` only consults ``reap_policy`` for
    ``CRASH_COMPLETE``. The default (SIGNAL_ONLY) config must still land the row.
    """
    payload = _shipped_salvage_payload()
    payload["ticket_id"] = "ph-1762-signal"
    now = _non_headless_terminal_phantom_fixture(
        tmp_config_dir,
        tmp_path,
        monkeypatch,
        ticket_id="ph-1762-signal",
        last_result=payload,
    )

    with freezegun.freeze_time(now):
        reconcile()

    reloaded = next(s for s in load_state().sessions if s.id == "ph-1762-signal")
    assert reloaded.status == SessionStatus.COMPLETED
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-1762-signal")
    assert task.status == QueueItemStatus.COMPLETED


def test_reconcile_unparseable_terminal_phantom_falls_through_to_crash(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1762: a terminal-*shaped* but unvalidatable last_result no longer stalls.

    ``_has_terminal_sentinel`` is a bare ``"status" in dict`` key check, so a
    stale or foreign shape satisfied it and was skipped forever -- and #1470's
    stalled sweep deliberately short-circuits an unroutable foreign result
    without dispositioning it. With nothing to reconstruct there is nothing to
    route, so the session must fall through to the ordinary CRASH_COMPLETE
    pipeline and the row reverts for another attempt under ``reap_policy: auto``.
    """
    now = _non_headless_terminal_phantom_fixture(
        tmp_config_dir,
        tmp_path,
        monkeypatch,
        ticket_id="ph-1762-junk",
        last_result={"status": "shipped"},
    )
    monkeypatch.setattr("cw.reconcile.core.load_orchestrator_config", _auto_config)

    with freezegun.freeze_time(now):
        reconcile()

    task = next(t for t in load_dev_queue().tasks if t.ticket_id == "ph-1762-junk")
    assert task.status == QueueItemStatus.PENDING


# ---------------------------------------------------------------------------
# #2513: a stage-mismatch refusal of an exited worker's result pages once
# ---------------------------------------------------------------------------

_STAGE_REFUSAL_RECORD_EVENT = "cw.reconcile._shared._stage_refusal.record_event"
_CANONICAL_PAGE_KEYS = {
    "session_id",
    "session_name",
    "client",
    "ticket_id",
    "claude_session_id",
    "paused_status",
    "breadcrumbs",
    "crashed",
    "lane",
}


def _dead_pages(consumer: str, ticket_id: str) -> list[dict[str, object]]:
    """Only the first-refusal pages; the veto-cap page has another status."""
    return _attention_events(
        consumer, ticket_id, paused_status=SENTINEL_STAGE_MISMATCH_DEAD_SESSION_REASON
    )


def _set_row(
    ticket_id: str,
    *,
    status: QueueItemStatus = QueueItemStatus.RUNNING,
    stage: Stage = Stage.REVIEW,
) -> TicketTask:
    task = TicketTask(
        ticket_id=ticket_id,
        client="client-a",
        status=status,
        session_id=ticket_id,
        stage=stage,
    )
    save_dev_queue(DevQueueStore(tasks=[task]))
    return task


def _staged_stage2_impl(ticket_id: str) -> dict[str, object]:
    payload = _stage_complete_payload()  # stage_reached="stage2_impl" (IMPL)
    payload["ticket_id"] = ticket_id
    return payload


def _phantom_refusal_scenario(
    tmp_path: Path,
    sid: str,
    *,
    row_status: QueueItemStatus = QueueItemStatus.RUNNING,
) -> tuple[CwState, TicketTask]:
    """An exited worker's transcript sentinel at stage2_impl, its row at REVIEW."""
    worktree = tmp_path / f"wt-{sid}"
    sess = _mk_phantom_daemon_session(
        sid,
        datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
        surface_ref="fake-short-id",
        worktree_path=worktree,
    )
    _write_salvage_transcript(
        Path.home(), worktree, f"csid-{sid}", _staged_stage2_impl(sid)
    )
    state = CwState(sessions=[sess])
    save_state(state)
    write_clients_yaml(staged_client("client-a", sentinel_mismatch_veto=True))
    return state, _set_row(sid, status=row_status)


def _phantom_route_pass(state: CwState, task: TicketTask) -> list[ProposedAction]:
    """One detect + routed-mutation pass; returns the candidates' actions."""
    from cw.reconcile import ProposedAction as Action
    from cw.reconcile import _detect_phantom_candidates
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    candidates = _detect_phantom_candidates(
        state,
        phantom_set={s.id for s in state.sessions},
        task_by_ticket={task.ticket_id: task},
        now=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    routed = [
        c for c in candidates if c.proposed_action is Action.ROUTE_EMITTED_SENTINEL
    ]
    _apply_phantom_routed_mutations(
        {s.id: s for s in state.sessions},
        routed,
        now=datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC),
    )
    return [c.proposed_action for c in candidates]


def test_reconcile_phantom_stage_mismatch_refusal_pages_once_across_ticks(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2513 end to end: the exited worker's refusal pages once, dead wording."""
    ticket_id = "ph-2513-e2e"
    now = _non_headless_terminal_phantom_fixture(
        tmp_config_dir,
        tmp_path,
        monkeypatch,
        ticket_id=ticket_id,
        last_result=_staged_stage2_impl(ticket_id),
    )
    _set_row(ticket_id)

    for tick in range(3):
        with freezegun.freeze_time(now + timedelta(seconds=60 * tick)):
            reconcile()

    pages = _dead_pages("test-phantom-2513-e2e", ticket_id)
    assert len(pages) == 1
    page = pages[0]
    assert set(page) == _CANONICAL_PAGE_KEYS
    assert page["client"] == "client-a"
    breadcrumbs = str(page["breadcrumbs"])
    assert breadcrumbs.startswith(
        "exited worker reported stage_complete at stage2_impl"
    )
    assert "the row is at stage review" in breadcrumbs
    assert f"cw spawn close --confirmed-dead --requeue {ticket_id}" in breadcrumbs
    reloaded = next(s for s in load_state().sessions if s.id == ticket_id)
    assert reloaded.status is SessionStatus.ACTIVE
    task = next(t for t in load_dev_queue().tasks if t.ticket_id == ticket_id)
    assert task.status not in (QueueItemStatus.PENDING, QueueItemStatus.CANCELLED)
    assert task.stage == Stage.REVIEW


def test_phantom_stage_mismatch_page_failure_leaves_unlatched_and_repages(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cw.reconcile import ProposedAction

    state, task = _phantom_refusal_scenario(tmp_path, "ph-2513-fail")
    writes_fail = {"on": True}
    failures = _failing_record_event(
        monkeypatch,
        target=_STAGE_REFUSAL_RECORD_EVENT,
        event_type=OrchestratorEventType.SESSION_NEEDS_ATTENTION,
        fail_for=lambda _payload: writes_fail["on"],
    )

    _phantom_route_pass(state, task)

    assert failures == [1]
    assert state.sessions[0].last_result is None
    assert _dead_pages("test-phantom-2513-fail-a", "ph-2513-fail") == []

    writes_fail["on"] = False
    actions = _phantom_route_pass(state, task)

    assert actions == [ProposedAction.ROUTE_EMITTED_SENTINEL]
    assert len(_dead_pages("test-phantom-2513-fail-b", "ph-2513-fail")) == 1
    assert state.sessions[0].last_result == {
        "paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON
    }


def test_phantom_non_stage_refusal_latches_without_paging(
    tmp_config_dir: Path,
    tmp_path: Path,
) -> None:
    """A PENDING row still carrying this session id: latched, never paged."""
    state, task = _phantom_refusal_scenario(
        tmp_path, "ph-2513-pending", row_status=QueueItemStatus.PENDING
    )

    _phantom_route_pass(state, task)

    assert _attention_events("test-phantom-2513-pending", "ph-2513-pending") == []
    assert state.sessions[0].last_result == {
        "paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON
    }


def test_phantom_already_latched_session_is_not_offered_and_never_pages(
    tmp_config_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2513 upgrade case: a session latched before the change is never paged.

    ``already_refused`` still routes it to the veto-cap path, whose page carries
    a different ``paused_status`` and is not counted here.
    """
    from cw.reconcile import ProposedAction

    ticket_id = "ph-2513-upgrade"
    latched = {**_staged_stage2_impl(ticket_id), "sentinel_advance_refused": True}
    now = _non_headless_terminal_phantom_fixture(
        tmp_config_dir,
        tmp_path,
        monkeypatch,
        ticket_id=ticket_id,
        last_result=latched,
    )
    task = _set_row(ticket_id)
    state = load_state()
    assert ProposedAction.ROUTE_EMITTED_SENTINEL not in _phantom_route_pass(
        CwState(sessions=[s for s in state.sessions if s.id == ticket_id]), task
    )

    for tick in range(3):
        with freezegun.freeze_time(now + timedelta(seconds=60 * tick)):
            reconcile()

    assert _dead_pages("test-phantom-2513-upgrade", ticket_id) == []


def test_compute_drift_ignores_ticket_task_session_id(
    tmp_config_dir: Path,
) -> None:
    """#1762: the three-namespace "session_id mismatch" is inert to phantom detection.

    ``TicketTask.session_id`` is cw's own ``Session.id``; the daemon roster
    reports ``Session.surface_ref``; transcript filenames carry
    ``Session.claude_session_id``. Reports of a "mismatch" compared values from
    different namespaces. ``compute_drift``/``_detect_phantom_candidates`` never
    read ``TicketTask.session_id`` at all, so a row pointing at a session id that
    resolves to nothing still yields the correct phantom candidate.
    """
    from cw.reconcile import ProposedAction, _detect_phantom_candidates, compute_drift

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("ph-1762-ns", started_at, surface_ref="gone-ref")
    state = CwState(sessions=[sess])
    save_state(state)
    save_dev_queue(
        DevQueueStore(
            tasks=[
                TicketTask(
                    ticket_id="ph-1762-ns",
                    client="client-a",
                    status=QueueItemStatus.RUNNING,
                    # Deliberately NOT sess.id: the shape the ticket reported.
                    session_id="a2fe4bd5",
                )
            ]
        )
    )

    now = started_at + timedelta(seconds=SPAWN_GRACE_SECONDS + 60)
    report = compute_drift(state, native_live={"live-ref"}, now=now)
    assert sess.id in report.phantom_session_ids

    candidates = _detect_phantom_candidates(
        state, phantom_set=set(report.phantom_session_ids), now=now
    )
    assert [c.proposed_action for c in candidates] == [ProposedAction.CRASH_COMPLETE]


def test_apply_phantom_routed_mutations_skips_a_sentinel_less_candidate(
    tmp_config_dir: Path,
) -> None:
    """#1762: the shared guard drops a candidate carrying no routed sentinel.

    Defensive: every ROUTE_EMITTED_SENTINEL producer sets ``routed_sentinel``.
    The guard exists so a future one that forgets cannot crash the act phase --
    it must skip the candidate, not complete the session off a ``None``.
    """
    from cw.reconcile import ProposedAction
    from cw.reconcile._shared import ReapCandidate
    from cw.reconcile.phantom import _apply_phantom_routed_mutations

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("ph-1762-noresult", started_at)
    candidate = ReapCandidate(
        session_id=sess.id,
        proposed_action=ProposedAction.ROUTE_EMITTED_SENTINEL,
        ticket_id="ph-1762-noresult",
        routed_sentinel=None,
    )
    accepted = _apply_phantom_routed_mutations(
        {sess.id: sess},
        [candidate],
        now=started_at,
    )

    assert accepted == []
    assert sess.status is SessionStatus.ACTIVE


# ---------------------------------------------------------------------------
# #1232: phantom surface stops are queued on the post-lock sink after the
# SESSION_COMPLETED emit, and run only at the drain.
# ---------------------------------------------------------------------------


class _OrderRecorder:
    """Records ``record_event`` emits and daemon stops into one ordered log."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.log: list[str] = []
        recorder = self

        class _Daemon(FakeNativeDaemonClient):
            def stop(self, short_id: str) -> None:
                recorder.log.append(f"stop:{short_id}")
                super().stop(short_id)

        def _record_event(
            event_type: OrchestratorEventType, *_a: object, **_k: object
        ) -> None:
            recorder.log.append(f"emit:{event_type.value}")

        self.daemon = _Daemon()
        monkeypatch.setattr(
            "cw.reconcile._deps.get_native_daemon_client", lambda: self.daemon
        )
        monkeypatch.setattr("cw.reconcile.phantom._events.record_event", _record_event)


def test_merged_phantom_emits_then_queues_stop_until_the_drain(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cw.reconcile import ProposedAction, ReapCandidate
    from cw.reconcile.phantom import _emit_phantom_terminal_events

    order = _OrderRecorder(monkeypatch)
    sess = _mk_phantom_daemon_session(
        "ph-1232-merged", datetime(2026, 1, 1, tzinfo=UTC), surface_ref="merged-ref"
    )
    candidate = ReapCandidate(
        session_id=sess.id,
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="ph-1232-merged",
        client="client-a",
    )
    sink = DeferredReconcileJobs()

    _emit_phantom_terminal_events({sess.id: sess}, [], [candidate], [], deferred=sink)

    assert order.log == [f"emit:{OrchestratorEventType.SESSION_COMPLETED.value}"]
    assert [job.label for job in sink.post_lock] == ["surface_stop:merged-ref"]

    run_post_lock_jobs(sink)

    assert order.log == [
        f"emit:{OrchestratorEventType.SESSION_COMPLETED.value}",
        "stop:merged-ref",
    ]


def test_routed_phantom_emits_then_queues_stop_until_the_drain(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cw.reconcile import ProposedAction, ReapCandidate
    from cw.reconcile.phantom import _emit_phantom_routed_events

    order = _OrderRecorder(monkeypatch)
    sess = _mk_phantom_daemon_session(
        "ph-1232-routed", datetime(2026, 1, 1, tzinfo=UTC), surface_ref="routed-ref"
    )
    candidate = ReapCandidate(
        session_id=sess.id,
        proposed_action=ProposedAction.ROUTE_EMITTED_SENTINEL,
        ticket_id="ph-1232-routed",
        routed_sentinel=AutoDevResult.model_validate(_stage_complete_payload()),
    )
    sink = DeferredReconcileJobs()

    _emit_phantom_routed_events({sess.id: sess}, [candidate], deferred=sink)

    assert order.log == [f"emit:{OrchestratorEventType.SESSION_COMPLETED.value}"]
    assert [job.label for job in sink.post_lock] == ["surface_stop:routed-ref"]

    run_post_lock_jobs(sink)

    assert order.log == [
        f"emit:{OrchestratorEventType.SESSION_COMPLETED.value}",
        "stop:routed-ref",
    ]


def test_merged_phantom_act_queues_stop_after_save_and_emit(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the act phase: the session is persisted COMPLETED and announced
    before the drain, and only the drain stops its surface."""
    from cw.reconcile import (
        ProposedAction,
        ReapCandidate,
        _act_on_phantom_candidates,
    )

    daemon = FakeNativeDaemonClient()
    monkeypatch.setattr("cw.reconcile._deps.get_native_daemon_client", lambda: daemon)
    state = _seed_phantom_task("ph-1232-act")
    candidate = ReapCandidate(
        session_id="ph-1232-act",
        proposed_action=ProposedAction.CRASH_COMPLETE,
        ticket_id="ph-1232-act",
        worktree_dirty=False,
        client="client-a",
    )
    sink = DeferredReconcileJobs()

    _act_on_phantom_candidates(
        state,
        [candidate],
        now=datetime(2026, 1, 1, 1, tzinfo=UTC),
        config=OrchestratorConfig(),
        merged_ticket_ids=frozenset({"ph-1232-act"}),
        deferred=sink,
    )

    assert load_state().sessions[0].status is SessionStatus.COMPLETED
    completed = read_events(
        consumer="test-1232-phantom-act",
        event_types=[OrchestratorEventType.SESSION_COMPLETED],
    )
    assert len(completed) == 1
    assert daemon.stop_calls == []
    assert [job.label for job in sink.post_lock] == ["surface_stop:gone-ref"]

    run_post_lock_jobs(sink)

    assert daemon.stop_calls == ["gone-ref"]


# ---------------------------------------------------------------------------
# #2548: classification before the dirty check, shared by detect and capture
# ---------------------------------------------------------------------------


def _classify(
    session: Session, *, now: datetime, config: OrchestratorConfig | None = None
) -> _PreDirtyOutcome:
    return _classify_before_dirty_check(
        session, {}, now=now, config=config or OrchestratorConfig()
    )


def test_classify_before_dirty_check_route_salvage_and_advance_are_terminal(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    from cw.reconcile import ProposedAction

    home = Path.home()
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    routed = _mk_phantom_daemon_session(
        "cls-routed", started_at, worktree_path=tmp_path / "wt-routed"
    )
    routed.last_result = _shipped_salvage_payload("cls-routed")
    salvage = _mk_phantom_daemon_session(
        "cls-salvage",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=tmp_path / "wt-salvage",
    )
    _write_salvage_transcript(
        home,
        tmp_path / "wt-salvage",
        "csid-cls",
        _shipped_salvage_payload("cls-salvage"),
    )
    advance = _mk_phantom_daemon_session(
        "salv-stage",
        started_at,
        surface_ref="fake-short-id",
        worktree_path=tmp_path / "wt-advance",
    )
    _write_salvage_transcript(
        home, tmp_path / "wt-advance", "csid-adv", _stage_complete_payload()
    )

    actions = {s.id: _classify(s, now=started_at) for s in (routed, salvage, advance)}

    assert {sid: o.candidate is not None for sid, o in actions.items()} == {
        "cls-routed": True,
        "cls-salvage": True,
        "salv-stage": True,
    }
    assert actions["cls-routed"].candidate is not None
    assert (
        actions["cls-routed"].candidate.proposed_action
        is ProposedAction.ROUTE_EMITTED_SENTINEL
    )
    assert actions["cls-salvage"].candidate is not None
    assert (
        actions["cls-salvage"].candidate.proposed_action
        is ProposedAction.SALVAGE_COMPLETION
    )
    assert actions["salv-stage"].candidate is not None
    assert (
        actions["salv-stage"].candidate.proposed_action
        is ProposedAction.ROUTE_EMITTED_SENTINEL
    )
    for session in (routed, salvage, advance):
        assert not _needs_dirty_check(session, actions[session.id])


def test_classify_before_dirty_check_veto_is_terminal(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    from cw.reconcile import ProposedAction

    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    worktree = tmp_path / "wt-cls-veto"
    sess = _mk_phantom_daemon_session(
        "cls-veto", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    sess.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    _write_fresh_refused_transcript(Path.home(), worktree, "csid-cls-veto", now)

    outcome = _classify(sess, now=now)

    assert outcome.candidate is not None
    assert (
        outcome.candidate.proposed_action
        is ProposedAction.SENTINEL_STAGE_MISMATCH_VETOED
    )
    assert not _needs_dirty_check(sess, outcome)


def test_classify_before_dirty_check_plain_crash_carries_veto_fields(
    tmp_config_dir: Path, tmp_path: Path
) -> None:
    """No candidate yet: the session falls through to the dirty check, with
    the ticket, lane and #1449 cap-exhaustion fields carried for the tail."""
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    now = started_at + timedelta(minutes=5)
    worktree = tmp_path / "wt-cls-crash"
    plain = _mk_phantom_daemon_session("cls-crash", started_at, worktree_path=worktree)
    capped = _mk_phantom_daemon_session(
        "cls-capped", started_at, surface_ref="fake-short-id", worktree_path=worktree
    )
    capped.last_result = {"paused_status": _SENTINEL_STAGE_MISMATCH_REFUSED_REASON}
    capped.consecutive_sentinel_mismatch_vetoes = 2
    _write_fresh_refused_transcript(Path.home(), worktree, "csid-cls-capped", now)
    config = OrchestratorConfig(sentinel_mismatch_veto_cap=2)

    plain_outcome = _classify(plain, now=now, config=config)
    capped_outcome = _classify(capped, now=now, config=config)

    assert plain_outcome == _PreDirtyOutcome(None, "cls-crash", DEFAULT_LANE)
    assert _needs_dirty_check(plain, plain_outcome)
    assert capped_outcome.candidate is None
    assert capped_outcome.ticket_id == "cls-capped"
    assert capped_outcome.veto_cap_exhausted is True
    assert capped_outcome.veto_stale_seconds is not None
    assert _needs_dirty_check(capped, capped_outcome)


def test_needs_dirty_check_applies_to_all_workers(tmp_config_dir: Path) -> None:
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    user = _mk_session("cls-user", "dead-ref", started_at=started_at)

    outcome = _classify(user, now=started_at)

    assert outcome.candidate is None
    assert _needs_dirty_check(user, outcome)


def test_detect_reads_the_captured_store_hit(
    tmp_config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dirty and clean hits come straight from the store; detect never runs
    the live check."""
    started_at = datetime(2026, 1, 1, tzinfo=UTC)
    dirty = _mk_phantom_daemon_session(
        "hit-dirty", started_at, worktree_path=tmp_path / "wt-hit-dirty"
    )
    clean = _mk_phantom_daemon_session(
        "hit-clean", started_at, worktree_path=tmp_path / "wt-hit-clean"
    )
    checks = checks_with([dirty, clean], {"hit-dirty": "1 unpushed", "hit-clean": None})

    def _no_git(_client: str, _path: object) -> str | None:
        msg = "detect must not run the live dirty check"
        raise AssertionError(msg)

    monkeypatch.setattr("cw.reconcile._shared.worktree_dirty_reason_by_path", _no_git)

    candidates = _detect_phantom_candidates(
        CwState(sessions=[dirty, clean]),
        {dirty.id, clean.id},
        now=started_at,
        dirty_checks=checks,
    )

    reasons = {c.session_id: c.worktree_dirty_reason for c in candidates}
    assert reasons == {"hit-dirty": "1 unpushed", "hit-clean": None}


def _record_phantom_parses(
    monkeypatch: pytest.MonkeyPatch,
    warned_seen: list[tuple[str, object]] | None = None,
) -> list[tuple[str, object]]:
    """Record the scope_probes each phantom transcript parse receives (#2641).

    ``warned_seen``, when given, also collects ``(parse, warned_blocks)`` per
    call (#1394).
    """
    seen: list[tuple[str, object]] = []

    def _salvage(
        _session: object, *, scope_probes: object = None, warned_blocks: object = None
    ) -> None:
        seen.append(("salvage", scope_probes))
        if warned_seen is not None:
            warned_seen.append(("salvage", warned_blocks))

    def _parse(
        _session: object, *, scope_probes: object = None, warned_blocks: object = None
    ) -> None:
        seen.append(("advance", scope_probes))
        if warned_seen is not None:
            warned_seen.append(("advance", warned_blocks))

    monkeypatch.setattr("cw.reconcile._shared.salvage_terminal_result", _salvage)
    monkeypatch.setattr(
        "cw.reconcile.phantom._detect._parse_any_sentinel_from_transcript", _parse
    )
    return seen


def test_detect_forwards_scope_probes_to_salvage_and_advance(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2641: the in-lock detect hands reconcile()'s store to both parses."""
    from cw.reconcile._shared import new_scope_probes

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-scope-fwd", started_at)
    store = new_scope_probes()
    seen = _record_phantom_parses(monkeypatch)

    _detect_phantom_candidates(
        CwState(sessions=[sess]),
        phantom_set={sess.id},
        now=started_at,
        scope_probes=store,
    )

    assert [name for name, _ in seen] == ["salvage", "advance"]
    assert all(probes is store for _, probes in seen)


def test_dirty_check_capture_classifies_without_scope_probes(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2641: the lockless dirty-check pre-pass never applies a scope store."""
    from cw.reconcile.dirty_checks import DirtyChecks
    from cw.reconcile.phantom import capture_phantom_dirty_checks

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-scope-cap", started_at)
    seen = _record_phantom_parses(monkeypatch)

    capture_phantom_dirty_checks(
        CwState(sessions=[sess]),
        {sess.id},
        {},
        now=started_at,
        config=OrchestratorConfig(),
        checks=DirtyChecks(),
    )

    assert [name for name, _ in seen] == ["salvage", "advance"]
    assert all(probes is None for _, probes in seen)


def test_detect_forwards_warned_blocks_to_salvage_and_advance(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1394: the in-lock detect hands the caller's dedup set to both parses."""
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-warned-fwd", started_at)
    warned_seen: list[tuple[str, object]] = []
    _record_phantom_parses(monkeypatch, warned_seen)
    warned: set[str] = set()

    _detect_phantom_candidates(
        CwState(sessions=[sess]),
        phantom_set={sess.id},
        now=started_at,
        warned_blocks=warned,
    )

    assert [name for name, _ in warned_seen] == ["salvage", "advance"]
    assert all(seen is warned for _, seen in warned_seen)


def test_detect_default_passes_no_warned_blocks(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-warned-none", started_at)
    warned_seen: list[tuple[str, object]] = []
    _record_phantom_parses(monkeypatch, warned_seen)

    _detect_phantom_candidates(
        CwState(sessions=[sess]),
        phantom_set={sess.id},
        now=started_at,
    )

    assert [name for name, _ in warned_seen] == ["salvage", "advance"]
    assert all(seen is None for _, seen in warned_seen)


def test_dirty_check_capture_forwards_warned_blocks_to_salvage_and_advance(
    tmp_config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1394: the lockless dirty-check pre-pass shares the dedup set too."""
    from cw.reconcile.dirty_checks import DirtyChecks
    from cw.reconcile.phantom import capture_phantom_dirty_checks

    started_at = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    sess = _mk_phantom_daemon_session("phantom-warned-cap", started_at)
    warned_seen: list[tuple[str, object]] = []
    _record_phantom_parses(monkeypatch, warned_seen)
    warned: set[str] = set()

    capture_phantom_dirty_checks(
        CwState(sessions=[sess]),
        {sess.id},
        {},
        now=started_at,
        config=OrchestratorConfig(),
        checks=DirtyChecks(),
        warned_blocks=warned,
    )

    assert [name for name, _ in warned_seen] == ["salvage", "advance"]
    assert all(seen is warned for _, seen in warned_seen)
